"""市场观察进程，独立于 Web 读取服务运行来源任务。"""

import argparse
import json
import os
import signal
from pathlib import Path
from threading import Event, Thread

from .contracts import ObservationError
from .simple_config import load_config
from .simple_store import SimpleStore, migrate_legacy_root, utc_now
from .task_runner import TaskRunner
from .tasks import build_tasks


def _serve(store, runner, *, managed=False):
    """收到停止信号后结束派发，并定时写入供 Web 展示的独立守护心跳。"""
    stopped = Event()
    started_at = utc_now()

    def stop(_signum, _frame):
        """信号处理只设置停止标记。"""
        stopped.set()

    def pulse():
        """定期更新常驻心跳；异常不影响任务调度。"""
        while True:
            try:
                store.set_state('daemon_heartbeat', dict(
                    state='running', pid=os.getpid(), started_at=started_at, updated_at=utc_now()))
            except Exception:
                pass
            if stopped.wait(30):
                break

    previous = {signum: signal.signal(signum, stop) for signum in (signal.SIGINT, signal.SIGTERM)}
    beacon = Thread(target=pulse, name='observation-heartbeat', daemon=True)
    beacon.start()
    try:
        runner.run_daemon(stopped)
    finally:
        stopped.set()
        from .tasks.stock_pool import stop_baostock_workers

        stop_baostock_workers()
        beacon.join(timeout=2)
        finished = runner.close(cancel_pending=True, grace=5 if managed else None)
        try:
            store.set_state('daemon_heartbeat', dict(
                state='stopped', pid=os.getpid(), started_at=started_at, updated_at=utc_now()))
        except Exception:
            pass
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if not finished and managed:
            # 此时刷新锁仍属本进程，发布入口已封闭。仅专用进程可以跳过
            # 解释器退出时对阻塞网络线程的无限等待。
            print('观察服务已停止发布，取消未返回的外部采集请求', flush=True)
            os._exit(0)


def main(argv=None, *, managed=False):
    """按配置维护一个观察根，单轮和迁移输出可读的 JSON 摘要。"""
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument('--daemon', action='store_true', help='按配置间隔运行任务')
    mode.add_argument('--once', action='store_true', help='执行一轮启用的任务')
    mode.add_argument('--migrate-from', type=Path, help='读取旧观察数据根')
    cli.add_argument('--config', type=Path, help='观察任务 JSON 配置')
    cli.add_argument('--task', help='仅执行指定任务 ID')
    cli.add_argument('--to', type=Path, help='迁移目标数据根')
    args = cli.parse_args(argv)
    if args.migrate_from is not None:
        if args.to is None or args.config is not None or args.task is not None:
            cli.error('迁移需要 --migrate-from 和 --to')
        try:
            store = migrate_legacy_root(args.migrate_from, args.to)
        except (ObservationError, ValueError, OSError) as error:
            cli.error(str(error))
        print(json.dumps({'status': 'migrated', 'data_root': str(store.root)}, ensure_ascii=False))
        return 0
    if args.config is None or args.to is not None or (args.task is not None and not args.once):
        cli.error('运行任务需要 --config，--task 仅用于 --once')

    try:
        config = load_config(args.config)
        store = SimpleStore(config.data_root)
        with store.refresh_owner():
            tasks = build_tasks(store, config)
            runner = TaskRunner(store, config, tasks)
            if args.daemon:
                _serve(store, runner, managed=managed)
                return 0
            try:
                if args.task is not None:
                    if args.task not in runner.tasks:
                        cli.error(f'任务未登记 {args.task}')
                    runs = [runner.run_one(args.task)]
                else:
                    runs = runner.run_all()
                print(json.dumps(runs, ensure_ascii=False, indent=2))
                return int(any(run['status'] != 'ok' for run in runs))
            finally:
                runner.close()
    except (ObservationError, ValueError, OSError, KeyError, TypeError) as error:
        cli.error(str(error))


if __name__ == '__main__':
    raise SystemExit(main())
