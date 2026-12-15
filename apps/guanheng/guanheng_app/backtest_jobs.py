"""Admission, persistence and recovery for trusted native backtest jobs."""
from datetime import date
from hashlib import sha256
from importlib.util import find_spec
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Lock, Thread
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field

from . import process_evidence as processes
from . import backtest_replay
from .backtest_shelf import is_shelved
from .job_publication import RUNNING, atomic, completed, digest, now, owned_output, read, visible
from .run_admission import Admission, problem
from .strategy_manifest import CtaSlippage, Manifest, RunOptions


DEMOS = {'dual_thrust_etf': 'cta', 'hft_if': 'hft'}
STRATEGY_ID = r'^[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,63}$'
BacktestState = Literal['accepted', 'running', 'publishing', 'completed', 'failed', 'cancelling', 'cancelled', 'unknown']
TERMINAL = {'completed', 'failed', 'cancelled'}


def discover(strategy_root):
    # Only source directories, never a path supplied by a request or a generated run.
    root = Path(strategy_root).resolve()
    folders = {}
    for pattern in ('*/strategy.json', '*/*/strategy.json'):
        for path in sorted(root.glob(pattern)):
            try:
                if (path.resolve() != path or any(p.startswith('.') for p in path.relative_to(root).parts)
                        or not path.is_file() or path.stat().st_size > 262144):
                    continue
                spec = read(path)
                name = spec['id']
                if not re.fullmatch(STRATEGY_ID, name) or not re.fullmatch(STRATEGY_ID, str(spec.get('version', 'v1'))):
                    continue
                if not re.fullmatch(r"[^\x00-\x1f\x7f]{1,80}", spec['name']):
                    continue
                folders[name] = None if name in folders else path.parent
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                continue
    return {k: v for k, v in folders.items() if v is not None}


def demo_manifest(strategy_root, strategy, mode):
    return Manifest(discover(strategy_root)[strategy], strategy, mode)


def strategy_version(manifest):
    fallback = 'resonance-regime-v1' if manifest.data['id'] == 'resonance_v1' else 'v1'
    return str(manifest.data.get('version', fallback))


def local_registrations(settings):
    from .settings import StrategyRegistration
    items = {(r.strategy_id, r.strategy_version): r for r in settings.strategy_registrations}
    for key in discover(settings.strategy_root):
        for mode in ('backtest', 'online'):
            try:
                manifest = demo_manifest(Path(settings.strategy_root), key, mode)
                version = strategy_version(manifest)
                items.setdefault((key, version), StrategyRegistration(
                    strategy_id=key, strategy_version=version, display_name=manifest.data['name']))
                break
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return tuple(items.values())


class BacktestRequest(RunOptions):
    model_config = ConfigDict(extra='forbid')
    strategy: str = Field(pattern=STRATEGY_ID)
    strategy_version: str | None = None
    start: date
    end: date
    slippage: CtaSlippage | None = None


class BacktestJobs:
    def __init__(self, settings, admission=None):
        self.settings = settings
        self.strategy_root = Path(settings.strategy_root)
        self.python = settings.backtest_python or sys.executable
        self.root = Path(settings.backtest_archive_root).resolve() if settings.backtest_archive_root else None
        self.admission = admission or Admission(self.root/'.control' if self.root else None)
        self.lock = Lock()
        self.dispatching = set()

    def availability(self, name):
        if not self.root:
            return '请配置回测归档目录 backtest_archive_root'
        python = Path(self.python)
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            return '回测解释器路径无效，请检查 backtest_python'
        if not self.settings.backtest_python and find_spec('wtpy') is None:
            return '观衡当前 Python 环境未安装 wtpy。可安装 wtpy，或在观衡配置文件中指定 backtest_python'
        try:
            manifest = demo_manifest(self.strategy_root, name, 'backtest')
        except (ValueError, OSError, KeyError, TypeError):
            return '请检查 strategy_root 下的策略清单和回测入口'
        if manifest.data['backtest'].get('market_data', {}).get('mode') == 'wt_local' and (
                not self.settings.market_data_config or not Path(self.settings.market_data_config).is_file()):
            return '请配置策略的 WT 本地行情目录和交易日历'
        return None

    def directory(self, key):
        if self.root is None:
            raise problem(503, 'archive_unconfigured', '未配置回测归档目录')
        directory = self.root/'.jobs'/key.hex
        if directory.resolve() != directory:
            raise problem(409, 'task_location_conflict', '回测任务目录不在受管归档位置')
        return directory

    def keys(self):
        if self.root is None:
            return ()
        try:
            return tuple(UUID(hex=path.name) for path in (self.root/'.jobs').iterdir()
                         if re.fullmatch(r'[a-f0-9]{32}', path.name) and path.is_dir())
        except FileNotFoundError:
            return ()

    def _prepare(self, body):
        if body.end < body.start:
            raise problem(422, 'invalid_date_range', '结束日期早于开始日期', field='end')
        if body.strategy not in discover(self.strategy_root):
            raise problem(422, 'unknown_strategy', '策略清单不存在或编号重复')
        reason = self.availability(body.strategy)
        if reason:
            raise problem(503, 'backtest_unavailable', reason)
        manifest = demo_manifest(self.strategy_root, body.strategy, 'backtest')
        version = strategy_version(manifest)
        if body.strategy_version is not None and body.strategy_version != version:
            raise problem(409, 'strategy_version_unavailable', '请求的策略版本当前不可执行', field='strategy_version')
        try:
            values = manifest.settings(body)
        except ValueError as error:
            raise problem(422, 'invalid_parameters', str(error), field='parameters') from error
        values.update(start=body.start.isoformat(), end=body.end.isoformat(), strategy_version=version)
        if manifest.data['engine'] == 'cta':
            values['slippage'] = (body.slippage or CtaSlippage()).model_dump()
        elif body.slippage is not None:
            raise problem(422, 'invalid_slippage', 'HFT 示例不支持 CTA 滑点', field='slippage')
        return manifest, values

    def start(self, key, body):
        directory = self.directory(key)
        request_data = body.model_dump(mode='json', exclude_unset=True)
        with self.admission.lock:
            duplicate = self._duplicate(directory, request_data)
            if not duplicate:
                self.admission.require_open()
        if duplicate:
            return self.status(key)
        manifest, values = self._prepare(body)
        with self.admission.lock:
            duplicate = self._duplicate(directory, request_data)
            if not duplicate:
                self.admission.require_open()
                stage = directory.with_name('.' + key.hex)
                stage.mkdir(parents=True, exist_ok=True)
                atomic(stage/'request.json', request_data)
                atomic(stage/'settings.json', values)
                atomic(stage/'accepted.json', dict(accepted_at=now(), parameters_digest=digest(values)))
                stage.rename(directory)
                with self.lock:
                    self.dispatching.add(key)
        if not duplicate:
            Thread(target=self._launch, args=(key, directory, manifest, body), daemon=True).start()
        return self.status(key)

    @staticmethod
    def _duplicate(directory, request_data):
        if not directory.exists():
            return False
        if read(directory/'request.json') != request_data:
            raise problem(409, 'task_key_conflict', '任务编号已用于其他请求')
        return True

    def _command(self, directory, manifest, body):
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
            helper = self.strategy_root/'market_data.py'
            if helper.is_file():
                shutil.copyfile(helper, demos.parent/helper.name)
            script = demos/demo/manifest.entry
        else:
            script = manifest.folder/manifest.entry
        if (manifest.data['backtest'].get('market_data', {}).get('mode') == 'wt_local'
                and self.settings.market_data_config):
            extra += ['--market-data-config', str(Path(self.settings.market_data_config).resolve())]
        worker = Path(__file__).with_name('backtest_worker.py')
        return [sys.executable, '-B', str(worker), self.python, '-B', str(script),
                '--start', body.start.isoformat(), '--end', body.end.isoformat(), *extra]

    def _launch(self, key, directory, manifest, body):
        environment = dict(os.environ, GUANHENG_BACKTEST_ARCHIVE_ROOT=str(self.root),
                           GUANHENG_BACKTEST_JOB_RECEIPT=str(directory/'archive.txt'), PYTHONIOENCODING='utf-8')
        try:
            self._run_worker(directory, manifest, body, environment)
        finally:
            with self.lock:
                self.dispatching.discard(key)
        self.status(key)

    def _run_worker(self, directory, manifest, body, environment):
        try:
            command = self._command(directory, manifest, body)
            with self.lock:
                if (directory/'cancel.json').exists():
                    return
                atomic(directory/'worker_launch.json', dict(started_at=now()))
            with (directory/'run.log').open('wb') as log:
                proc = subprocess.Popen(command, cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT, start_new_session=(os.name != 'nt'),
                                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0)
        except OSError:
            with self.lock:
                atomic(directory/'engine_exit.json', dict(launched=False, tree_exited=True, stage='launch',
                                                           finished_at=now()))
            return
        # 保留本进程的分派证据，覆盖 Popen 返回至 worker.json 持久化之间的窗口。
        proc.wait()

    def cancel(self, key):
        with self.lock:
            status = self._status(key)
            if status['state'] not in TERMINAL:
                directory = self.directory(key)
                if not (directory/'cancel.json').exists():
                    atomic(directory/'cancel.json', dict(requested_at=now()))
                status = self._status(key)
            return status

    def status(self, key, *, with_progress=False):
        with self.lock:
            result = self._status(key)
        if with_progress and result['state'] == 'running':
            sample = backtest_replay.progress(self.root, self.directory(key), result)
            if sample is not None:
                result['progress'] = sample
        return result

    def _status(self, key):
        directory = self.directory(key)
        body = read(directory/'request.json')
        if body is None:
            raise problem(404, 'task_not_found', '未找到回测任务')
        accepted = read(directory/'accepted.json') or {}
        base = dict(key=str(key), strategy=body.get('strategy'), strategy_version=(
            body.get('strategy_version') or (read(directory/'settings.json') or {}).get('strategy_version')),
                    start=body.get('start'), end=body.get('end'), accepted_at=accepted.get('accepted_at'))
        try:
            return dict(base, **self._reconcile(key, directory))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return dict(base, state='unknown', message='无法核实回测进程或原生回执')

    def _reconcile(self, key, directory):
        terminal = read(directory/'finished.json')
        cancel = (directory/'cancel.json').exists()
        if terminal:
            if terminal['state'] == 'completed':
                relative = terminal['relative']
                target = self.root/relative
                if terminal.get('files'):
                    if (directory/'shelf.json').is_file() and is_shelved(self.root, directory):
                        return dict(state='completed', archived=True, message='报告已归档，可在回测记录的归档管理中恢复',
                                    finished_at=terminal.get('finished_at'))
                    if owned_output(self.root, directory) != target or not visible(self.root, target):
                        raise ValueError('Original backtest evidence has changed')
                elif (target.resolve() != target or not target.is_relative_to(self.root)
                      or (target/RUNNING).exists() or not (target/'funds.csv').is_file()):
                    raise ValueError('Legacy backtest evidence is absent')
                return dict(state='completed', run_id=sha256(relative.encode()).hexdigest()[:32],
                            finished_at=terminal.get('finished_at'))
            return dict(state=terminal['state'], finished_at=terminal.get('finished_at'),
                        message='回测失败，请查看任务目录内的 run.log' if terminal['state'] == 'failed' else None)
        exit_evidence = read(directory/'engine_exit.json')
        tree_exited = exit_evidence is not None and exit_evidence.get('tree_exited') is True
        # 引擎退出凭证已发布后，旧 PID 即使被复用也不再属于本任务。
        worker = None if tree_exited else read(directory/'worker.json')
        engine = None if tree_exited else read(directory/'engine.json')
        if worker and processes.match(worker):
            if cancel:
                return dict(state='cancelling')
            output = owned_output(self.root, directory) if exit_evidence else None
            return dict(state='publishing' if output is not None else 'running')
        if engine and processes.members(engine):
            if cancel:
                processes.signal_engine(engine, force=True)
            return dict(state='cancelling' if cancel else 'unknown', message='回测工作进程退出，引擎仍在运行')
        if key in self.dispatching:
            return dict(state='cancelling' if cancel else 'publishing' if tree_exited else 'accepted')
        if (directory/'worker_launch.json').exists() and worker is None and not exit_evidence:
            return dict(state='unknown', message='无法核实回测工作进程是否已创建')
        if (directory/'engine_launch.json').exists() and engine is None and not exit_evidence:
            return dict(state='unknown', message='无法核实回测引擎是否已创建')
        if not (directory/'accepted.json').is_file() and not worker and not exit_evidence:
            return dict(state='unknown', message='旧回测任务缺少可核实的进程记录')
        output = owned_output(self.root, directory, allow_quarantine=cancel)
        if output is not None and not (output/RUNNING).exists():
            formal = completed(self.root, directory, output)
            if formal is not None:
                atomic(directory/'finished.json', formal)
                return self._reconcile(key, directory)
            if (not exit_evidence or exit_evidence.get('launched') is not True
                    or exit_evidence.get('tree_exited') is not True or type(exit_evidence.get('exit_code')) is not int):
                return dict(state='unknown', message='回测目录已释放，但缺少引擎退出证据')
        if cancel:
            if output is not None and (output/RUNNING).exists():
                incomplete = directory/'incomplete'
                incomplete.mkdir(exist_ok=True)
                output.rename(incomplete/output.name)
            state = 'cancelled'
        elif worker or exit_evidence:
            state = 'failed'
        else:
            return dict(state='unknown', message='受理后未取得回测工作进程证据')
        atomic(directory/'finished.json', dict(state=state, finished_at=now()))
        return self._reconcile(key, directory)

    def tasks(self, keys, state=None):
        result = []
        for key in keys:
            try:
                item = self.status(key)
            except (OSError, ValueError, TypeError):
                item = dict(key=str(key), state='unknown', message='无法读取回测任务记录')
            if state is None or item['state'] == state:
                result.append(item)
        return sorted(result, key=lambda item: (item.get('accepted_at') or '', item['key']), reverse=True)
