"""通过显式配置执行观察来源任务。"""

import argparse
import json
from pathlib import Path

from ..contracts import ObservationError
from ..simple_config import load_config
from ..simple_store import SimpleStore
from ..task_runner import TaskRunner
from . import build_tasks


def main():
    """执行一个任务或全部已启用任务，输出实际落盘回执。"""
    cli = argparse.ArgumentParser(description='独立市场观察任务')
    cli.add_argument('--config', type=Path, required=True, help='明文任务配置路径')
    cli.add_argument('--task', help='仅执行指定任务 ID')
    args = cli.parse_args()
    config = load_config(args.config)
    store = SimpleStore(config.data_root)
    try:
        with store.refresh_owner():
            runner = TaskRunner(store, config, build_tasks(store, config))
            try:
                if args.task is not None and args.task not in runner.tasks:
                    cli.error(f'任务未登记 {args.task}')
                runs = [runner.run_one(args.task)] if args.task else runner.run_all()
                print(json.dumps(runs, ensure_ascii=False, indent=2))
                return int(any(run['status'] != 'ok' for run in runs))
            finally:
                runner.close()
    except ObservationError as error:
        cli.error(str(error))


if __name__ == '__main__':
    raise SystemExit(main())

