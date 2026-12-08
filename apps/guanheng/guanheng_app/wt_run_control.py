"""观衡本机运行入口。回测由独立 wtpy 进程执行，在线组合由 WtMonSvr 拥有。"""
from datetime import date
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .strategy_manifest import CtaSlippage, Manifest, RunOptions
from .ui_origin import require_ui_origin

from .qmt_market import protocol_directory


DEMOS = {'dual_thrust_etf': 'cta', 'hft_if': 'hft'}


def demo_manifest(strategy_root, strategy, mode):
    if strategy == 'resonance_v1':
        folder = strategy_root/'strategy_v1_wtpy'
    else:
        folder = strategy_root/'wtpy_demos'/DEMOS[strategy]
    return Manifest(folder, strategy, mode)


class BacktestRequest(RunOptions):
    model_config = ConfigDict(extra='forbid')
    strategy: Literal['dual_thrust_etf', 'hft_if', 'resonance_v1']  # 可执行的工程策略
    start: date  # 回测起始交易日期
    end: date  # 回测结束交易日期
    slippage: CtaSlippage | None = None  # CTA 示例回测的模拟滑点。


class GroupRequest(RunOptions):
    model_config = ConfigDict(extra='forbid')
    strategy: Literal["dual_thrust_etf", "hft_if", "resonance_v1"] | None = None  # 空值使用原有登记。
    group_id: str  # 操作员看到并确认的组，必须匹配本机绑定
    action: Literal['start', 'stop']  # 期望的组合进程状态


def local_write(request):
    require_ui_origin(request, '运行控制仅接受本机同源页面')
    if (request.client is None or request.client.host not in ('127.0.0.1', '::1')
            or request.url.hostname not in ('localhost', '127.0.0.1', '::1') or request.headers.get('origin') is None):
        raise HTTPException(403, '请在观衡所在机器的本机页面操作')


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


class BacktestJobs:
    def __init__(self, settings):
        self.settings = settings
        self.strategy_root = Path(settings.strategy_root)
        self.stubs = protocol_directory(settings.qmt_market_pair_dir, settings.qmt_client_stubs)
        self.python = settings.backtest_python or sys.executable
        self.root = Path(settings.backtest_archive_root).resolve() if settings.backtest_archive_root else None
        self.lock = Lock()
        self.active = set()

    def availability(self, name):
        if not self.root:
            return '请配置回测归档目录 backtest_archive_root'
        python = Path(self.python)
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            return '回测解释器路径无效，请检查 backtest_python'
        if not self.settings.backtest_python and find_spec('wtpy') is None:
            return '观衡当前 Python 环境未安装 wtpy。可安装 wtpy，或在观衡配置文件中指定 backtest_python'
        try:
            demo_manifest(self.strategy_root, name, 'backtest')
        except (ValueError, OSError, KeyError, TypeError):
            return '请检查 strategy_root 下的策略清单和回测入口'
        if name == 'resonance_v1' and (not Path(self.settings.qmt_market_client_config).is_file()
                or self.stubs is None or not self.stubs.is_dir()):
            return '请配置 QMT 历史客户端和协议桩'
        return None

    def directory(self, key):
        if self.root is None:
            raise HTTPException(503, '未配置回测归档目录')
        return self.root/'.jobs'/key.hex

    def status(self, key):
        directory = self.directory(key)
        if not (directory/'request.json').is_file():
            raise HTTPException(404, '未找到回测任务')
        finished = directory/'finished.json'
        if finished.is_file():
            result = json.loads(finished.read_bytes())
            if result['state'] == 'completed':
                run_id = sha256(result['relative'].encode()).hexdigest()[:32]
                return dict(state='completed', run_id=run_id)
            return dict(state='failed', message='回测失败，请查看任务目录内的 run.log')
        return dict(state='running' if key in self.active else 'unknown',
                    message='等待引擎发布结果' if key in self.active else '观衡已重新启动，等待原任务回执')

    def start(self, key, body):
        if body.end < body.start:
            raise HTTPException(422, '结束日期早于开始日期')
        directory = self.directory(key)
        request_data = body.model_dump(mode='json', exclude_unset=True)
        with self.lock:
            if directory.exists():
                if not (directory/'request.json').is_file() or json.loads((directory/'request.json').read_bytes()) != request_data:
                    raise HTTPException(409, '任务编号已用于其他请求')
                return self.status(key)
            reason = self.availability(body.strategy)
            if reason:
                raise HTTPException(503, reason)
            manifest = demo_manifest(self.strategy_root, body.strategy, 'backtest')
            try:
                values = manifest.settings(body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            values.update(start=body.start.isoformat(), end=body.end.isoformat())
            if manifest.data['engine'] == 'cta':
                values['slippage'] = (body.slippage or CtaSlippage()).model_dump()
            elif body.slippage is not None:
                raise HTTPException(422, 'HFT 示例不支持 CTA 滑点')
            directory.mkdir(parents=True, exist_ok=False)
            save(directory/'request.json', request_data)
            env = dict(os.environ, GUANHENG_BACKTEST_ARCHIVE_ROOT=str(self.root),
                       GUANHENG_BACKTEST_JOB_RECEIPT=str(directory/'archive.txt'), PYTHONIOENCODING='utf-8')
            try:
                save(directory/'settings.json', values)
                extra = ['--settings', str(directory/'settings.json')]
                if body.strategy in DEMOS:
                    # 两次并发回测各自拥有 WT 的相对路径配置、缓存和日志。
                    demos = directory/'work'/'wtpy_demos'
                    shutil.copytree(self.strategy_root/'wtpy_demos/common', demos/'common')
                    shutil.copytree(self.strategy_root/'wtpy_demos/storage', demos/'storage')
                    demo = DEMOS[body.strategy]
                    (demos/demo).mkdir()
                    strategy_file = 'DualThrust.py' if demo == 'cta' else 'HftStraDemo.py'
                    for filename in (manifest.entry, 'configbt.yaml', 'strategy.py', strategy_file, 'strategy.json'):
                        destination = demos/demo/filename
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(manifest.folder/filename, destination)
                    shutil.copyfile(self.strategy_root/'backtest_paths.py', demos.parent/'backtest_paths.py')
                    script = demos/demo/manifest.entry
                else:
                    script = manifest.folder/manifest.entry
                    extra += ['--client', str(Path(self.settings.qmt_market_client_config).resolve()),
                             '--stubs', str(self.stubs.resolve())]
                with (directory/'run.log').open('wb') as log:
                    worker = Path(__file__).with_name('backtest_worker.py')
                    proc = subprocess.Popen([sys.executable, '-B', str(worker), self.python, '-B', str(script),
                        '--start', body.start.isoformat(), '--end', body.end.isoformat(), *extra],
                        cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            except OSError:
                save(directory/'finished.json', {'state':'failed', 'stage':'launch'})
                raise HTTPException(503, '回测进程启动失败') from None
            self.active.add(key)
            Thread(target=self._wait, args=(proc, key, directory), daemon=True).start()
            return self.status(key)

    def _wait(self, proc, key, directory):
        code = proc.wait()
        with self.lock:
            if not (directory/'finished.json').is_file():
                save(directory/'finished.json', {'state':'failed', 'exit_code':code})
            self.active.discard(key)


def router(settings, monitor):
    routes = APIRouter(prefix='/v1/ui')
    jobs = BacktestJobs(settings)

    def choices(mode):
        result = []
        for key in (*DEMOS, 'resonance_v1'):
            try:
                manifest = demo_manifest(jobs.strategy_root, key, mode)
                item = manifest.describe()
            except (OSError, TypeError, KeyError, ValueError):
                continue
            reason = jobs.availability(key) if mode == 'backtest' else None
            if mode == 'online' and not (manifest.folder/'online.local.json').is_file():
                reason = '请先配置本机 online.local.json'
            result.append(dict(item, unavailable=reason))
        return result

    @routes.get('/backtest-jobs')
    def catalogue():
        return choices('backtest')

    @routes.put('/backtest-jobs/{key}')
    def launch(key: UUID, body: BacktestRequest, request: Request):
        local_write(request)
        return jobs.start(key, body)

    @routes.get('/backtest-jobs/{key}')
    def status(key: UUID):
        with jobs.lock:
            return jobs.status(key)

    @routes.get('/strategy-control')
    def control_enabled():
        return dict(enabled=bool(monitor and monitor.control_enabled()), group_id=monitor.bound_group() if monitor else None,
                    strategies=choices('online'))

    @routes.post('/strategy-control')
    def control(body: GroupRequest, request: Request):
        local_write(request)
        if not monitor:
            raise HTTPException(503, '尚未配置 WtMonSvr')
        try:
            if body.strategy:
                if body.action != 'start':
                    raise HTTPException(422, '停止操作只需指定组名')
                manifest = demo_manifest(jobs.strategy_root, body.strategy, 'online')
                try:
                    values = manifest.settings(body)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                if not (manifest.folder/'online.local.json').is_file():
                    raise HTTPException(503, '请先配置本机 online.local.json')
                python = settings.online_python or sys.executable
                if not Path(python).is_absolute() or not Path(python).is_file() or not os.access(python, os.X_OK):
                    raise HTTPException(503, '在线策略解释器无效，请检查 online_python')
                return monitor.start_selected(monotonic()+6, body.group_id, manifest, values, python)
            return monitor.control(monotonic()+6, body.group_id, body.action)
        except PermissionError:
            raise HTTPException(403, '此实例未授权该组合启停') from None
        except KeyError:
            raise HTTPException(503, '清单或 WatchDog 返回值无效') from None
        except LookupError as exc:
            raise HTTPException(409, str(exc) or '请从策略清单选择要登记的策略') from None
        except (OSError, ValueError, RuntimeError):
            raise HTTPException(503, '未确认组合状态，请刷新后核对') from None

    return routes
