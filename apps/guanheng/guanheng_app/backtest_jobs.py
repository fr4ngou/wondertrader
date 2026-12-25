"""Admission, persistence and recovery for trusted native backtest jobs."""
from datetime import date
from hashlib import sha256
from importlib.util import find_spec
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Lock, Thread
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import process_evidence as processes
from . import backtest_replay
from .backtest_shelf import is_shelved
from .job_publication import RUNNING, atomic, completed, digest, now, owned_output, read, visible
from .run_admission import Admission, problem
from .strategy_manifest import GROUP_PATTERN, STRATEGY_ID, CtaSlippage, Manifest, RunOptions, discover_strategies as discover


BacktestState = Literal['accepted', 'running', 'publishing', 'completed', 'failed', 'cancelling', 'cancelled', 'unknown']
TERMINAL = {'completed', 'failed', 'cancelled'}


def member_budget(parameters):
    """只读取成员本金，在线策略的其他参数由各模式独立解析。"""
    for key in ('initial_cash', 'allocation_cash'):
        try:
            amount = float(parameters.get(key, 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(amount) and amount > 0:
            return amount
    return None


def demo_manifest(strategy_root, strategy, mode):
    return Manifest(discover(strategy_root)[strategy], strategy, mode)


def strategy_version(manifest):
    return str(manifest.data.get('version', 'v1'))


def local_registrations(settings):
    from .settings import StrategyRegistration
    # 旧部署登记可能仍含已撤下的八 ETF，归档由独立的读取路径展示。
    items = {
        (r.strategy_id, r.strategy_version): r
        for r in settings.strategy_registrations
        if r.strategy_id != 'resonance_v1'
    }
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


class SimulationFees(BaseModel):
    """联合现货回测的逐单费率。"""
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    commission_bps: float = Field(default=0, ge=0, le=1000)  # 双边佣金，基点
    minimum_fee: float = Field(default=0, ge=0, le=10**6)  # 单笔最低佣金，元
    sell_tax_bps: float = Field(default=0, ge=0, le=1000)  # 股票卖出税，基点


class BacktestRequest(RunOptions):
    """单策略保持旧请求；组合引用受管目录中的版本。"""
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    strategy: str | None = Field(default=None, pattern=STRATEGY_ID)  # 单策略或组主策略
    strategy_version: str | None = None  # 预期版本
    start: date  # 首日，含
    end: date  # 末日，含
    slippage: CtaSlippage | None = None  # 逐次成交滑点
    kind: Literal['strategy', 'group'] | None = None  # 可省略，由组编号推断
    group_id: str | None = Field(default=None, pattern=GROUP_PATTERN)  # 保存的组合
    group_revision: str | None = None  # 前端选中时的定义版本
    overrides: dict[str, RunOptions] = Field(default_factory=dict, max_length=15)  # 逐成员覆盖
    initial_capital: float | None = Field(default=None, gt=0, le=10**12)  # 共享本金，元
    fees: SimulationFees | None = None  # 仅组合撮合使用
    data_source: Literal['wt_local'] | None = None  # 组合仅正式 DSB
    t0_etfs: list[str] | None = None  # 联合回测允许当日卖出的 ETF 标准代码
    weights: dict[str, float] = Field(default_factory=dict)  # 成员相对预算

    @model_validator(mode='after')
    def validate_target(self):
        if self.group_id:
            if self.kind == 'strategy' or self.initial_capital is None or round(self.initial_capital, 2) != self.initial_capital:
                raise ValueError('组合需要以元为单位、最多两位小数的模拟本金')
        elif (not self.strategy or self.kind == 'group' or self.overrides or self.group_revision
              or self.t0_etfs is not None or self.weights or self.initial_capital is not None or self.fees or self.data_source):
            raise ValueError('请指定策略或为组合模拟条件选择组合')
        return self


class BacktestJobs:
    def __init__(self, settings, admission=None):
        self.settings = settings
        self.strategy_root = Path(settings.strategy_root)
        self.python = settings.backtest_python or sys.executable
        self.root = Path(settings.backtest_archive_root).resolve() if settings.backtest_archive_root else None
        self.admission = admission or Admission(self.root/'.control' if self.root else None)
        self.lock = Lock()
        self.dispatching = set()
        self.groups = None

    def availability(self, name):
        if not self.root:
            return '请配置回测归档目录 backtest_archive_root'
        python = Path(self.python)
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            return '回测解释器路径无效，请检查 backtest_python'
        try:
            manifest = demo_manifest(self.strategy_root, name, 'backtest')
        except (ValueError, OSError, KeyError, TypeError):
            return '请检查 strategy_root 下的策略清单和回测入口'
        is_wtgo_sample = (
            getattr(manifest, 'runtime', 'python') == 'wtgo'
            and manifest.market_data.get('mode') == 'sample_csv'
        )
        if not is_wtgo_sample and not self.settings.backtest_python and find_spec('wtpy') is None:
            return '观衡当前 Python 环境未安装 wtpy。可安装 wtpy，或在观衡配置文件中指定 backtest_python'
        if getattr(manifest, 'runtime', 'python') == 'wtgo':
            from strategies.host.wtgo_runtime import (
                porter_library_path,
                resolve_wt_runtime_dir,
                resolve_wtgo_binary,
            )

            repo_root = Path(__file__).resolve().parents[3]
            try:
                resolve_wtgo_binary(repo_root)
            except FileNotFoundError:
                return '未找到已编译的 wtgo 策略宿主，请先运行 python scripts/project_support/wtgo_build.py 或 scripts\\build.cmd wtgo'
            extra_candidates: list[Path] = []
            if self.settings.backtest_python:
                try:
                    bt_py = Path(self.settings.backtest_python).resolve()
                    for env_root in dict.fromkeys((bt_py.parent, bt_py.parents[1])):
                        win_dir = env_root / 'Lib' / 'site-packages' / 'wtpy' / 'wrapper' / 'x64'
                        if win_dir.is_dir():
                            extra_candidates.append(win_dir)
                        lib_dir = env_root / 'lib'
                        if lib_dir.is_dir():
                            for py_dir in sorted(lib_dir.glob('python*')):
                                for sub in ('linux', 'x64'):
                                    cand = py_dir / 'site-packages' / 'wtpy' / 'wrapper' / sub
                                    if cand.is_dir():
                                        extra_candidates.append(cand)
                except (OSError, IndexError, ValueError):
                    pass
            try:
                rt = resolve_wt_runtime_dir(repo_root, kind='backtest', extra_candidates=extra_candidates)
                porter_library_path(rt, 'backtest')
            except FileNotFoundError as exc:
                return f'未找到 WT 原生运行包或回测动态库：{exc}'
        if manifest.market_data.get('mode') == 'wt_local' and (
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
        if body.group_id:
            return self._prepare_group(body)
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
            values = manifest.settings(RunOptions(**body.model_dump(include=set(RunOptions.model_fields))))
        except ValueError as error:
            raise problem(422, 'invalid_parameters', str(error), field='parameters') from error
        values.update(start=body.start.isoformat(), end=body.end.isoformat(), strategy_version=version)
        if manifest.data['engine'] == 'cta':
            values['slippage'] = (body.slippage or CtaSlippage()).model_dump()
        elif body.slippage is not None:
            raise problem(422, 'invalid_slippage', 'HFT 示例不支持 CTA 滑点', field='slippage')
        return manifest, values

    def _prepare_group(self, body):
        row = self.groups.rows().get(body.group_id) if self.groups else None
        if not row or (body.group_revision and row['revision'] != body.group_revision):
            raise problem(409, 'group_changed', '请重新选择已登记组合')
        strategy = row['strategy_id']
        if body.strategy and body.strategy != strategy:
            raise problem(409, 'wrong_group', '主策略已更改')
        member_ids: list[str] = []
        if strategy:
            member_ids.append(strategy)
        for member in (row.get('definition') or {}).get('members') or []:
            if isinstance(member, dict):
                sid = member.get('strategy') or strategy
                if sid and sid not in member_ids:
                    member_ids.append(sid)
        for sid in member_ids:
            m_check = None
            for mode in ('backtest', 'online'):
                try:
                    m_check = demo_manifest(self.strategy_root, sid, mode)
                    break
                except (ValueError, OSError, KeyError, TypeError):
                    continue
            if m_check is None:
                raise problem(422, 'member_manifest_invalid', f'策略成员 {sid} 清单缺失或无效，无法启动联合回测')
            if getattr(m_check, 'runtime', 'python') == 'wtgo':
                raise problem(422, 'wtgo_joint_unsupported', 'Go (wtgo) 策略暂不支持组合联合回测，请按单策略分别运行回测；在线运行支持纯 Go 多成员策略组')
        if not self.settings.market_data_config or not Path(self.settings.market_data_config).is_file():
            raise problem(503, 'market_unconfigured', '联合回测需要本地正式 DSB 与交易日历配置')
        try:
            manifest = demo_manifest(self.strategy_root, strategy, 'backtest')
        except (ValueError, OSError, KeyError, TypeError):
            manifest = None
        reason = self.availability(strategy)
        if reason:
            raise problem(503, 'backtest_unavailable', reason)
        if manifest is None:
            manifest = demo_manifest(self.strategy_root, strategy, 'backtest')
        if manifest.engine != 'cta':
            raise problem(422, 'cta_required', '联合回测仅支持 CTA')
        if body.strategy_version and body.strategy_version != manifest.version:
            raise problem(409, 'strategy_version_unavailable', '缺少对应可执行版本')
        overrides = body.overrides
        try:
            values = manifest.settings(RunOptions(**body.model_dump(include=set(RunOptions.model_fields))))
            self.groups.attach(body.group_id, manifest, values, row=row, overrides=overrides)
            members = [dict(values, instance_name=strategy, strategy_version=manifest.version), *values['members']]
            members[0].pop('members')
            if any(getattr(item, 'runtime', 'python') == 'wtgo' for item in manifest.member_manifests.values()):
                raise problem(422, 'wtgo_joint_unsupported', 'Go (wtgo) 策略暂不支持组合联合回测，请按单策略分别运行回测；在线运行支持纯 Go 多成员策略组')
            period = values['parameters'].get('period')
            if not period or any(item['parameters'].get('period') != period for item in members):
                raise ValueError('所有 CTA 成员须使用相同主周期')
            sources = {strategy: body.parameters}
            for child in row['definition']['members']:
                name = child['name']
                sources[name] = {**child['parameters'], **overrides.get(name, RunOptions()).parameters}
            if body.weights and body.weights.keys() != sources.keys():
                raise ValueError('模拟权重须覆盖所有成员')
            defaults = {key: member_budget(params) for key, params in sources.items()}
            defaults[strategy] = defaults[strategy] or member_budget(row.get('primary_settings', {}).get('parameters', {}))
            weights = body.weights or (defaults if all(defaults.values()) else dict.fromkeys(sources, 1.0))
            if any(not 0 < weight <= 10**12 for weight in weights.values()):
                raise ValueError('模拟权重须为正数')
        except (TypeError, ValueError) as exc:
            raise problem(422, 'invalid_group_parameters', str(exc)) from exc
        t0 = body.t0_etfs
        if t0 is None:
            try:
                t0 = (read(Path(self.settings.market_data_config)) or {}).get('t0_etfs')
            except (ValueError, OSError) as exc:
                raise problem(503, 'market_unconfigured', '无法读取联合回测行情配置') from exc
        if t0 is not None:
            if not isinstance(t0, list) or any(not isinstance(code, str) or not re.fullmatch(
                    r'(SSE|SZSE)\.ETF\.[0-9]{6}', code) for code in t0):
                raise problem(422, 'invalid_t0_etfs', '请使用沪深 ETF 标准代码数组')
            values['t0_etfs'] = t0
        values.update(kind='group', group_id=body.group_id, strategy_version=manifest.version,
                      start=body.start.isoformat(), end=body.end.isoformat(), period=period,
                      weights=weights, explicit_weights=bool(body.weights), data_source='wt_local',
                      initial_capital=body.initial_capital, fees=(body.fees or SimulationFees()).model_dump(),
                      slippage=(body.slippage or CtaSlippage()).model_dump(),
                      manifests={key: digest(item.data) for key, item in manifest.member_manifests.items()})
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
        if body.group_id:
            worker = Path(__file__).with_name('backtest_worker.py')
            return [sys.executable, '-B', str(worker), self.python, '-B', '-m', 'strategies.host.joint_backtest',
                    *extra, '--strategy-root', str(self.strategy_root.resolve()),
                    '--market-data-config', str(Path(self.settings.market_data_config).resolve())]
        script = manifest.folder/manifest.entry
        if (manifest.market_data.get('mode') == 'wt_local'
                and self.settings.market_data_config):
            extra += ['--market-data-config', str(Path(self.settings.market_data_config).resolve())]
        worker = Path(__file__).with_name('backtest_worker.py')
        if script.is_file():
            entry_cmd = [self.python, '-B', str(script)]
        else:
            host_script = (Path(__file__).resolve().parents[3] / 'strategies/host/launch.py').resolve()
            entry_cmd = [
                self.python,
                '-B',
                str(host_script),
                'backtest',
                manifest.id,
                '--strategy-root',
                str(Path(self.settings.strategy_root).resolve()),
            ]
        return [sys.executable, '-B', str(worker), *entry_cmd,
                '--start', body.start.isoformat(), '--end', body.end.isoformat(), *extra]

    def _launch(self, key, directory, manifest, body):
        repo_root = str(Path(__file__).resolve().parents[3])
        prev_py = os.environ.get('PYTHONPATH', '')
        py_path = os.pathsep.join([p for p in (prev_py, repo_root) if p])
        environment = dict(os.environ, PYTHONPATH=py_path,
                           GUANHENG_BACKTEST_ARCHIVE_ROOT=str(self.root),
                           GUANHENG_BACKTEST_JOB_RECEIPT=str(directory/'archive.txt'), PYTHONIOENCODING='utf-8')
        try:
            self._run_worker(directory, manifest, body, environment)
        finally:
            with self.lock:
                self.dispatching.discard(key)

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
        if body.get('group_id'):
            snapshot = read(directory/'settings.json')
            base.update(kind='group', group_id=body['group_id'])
            if snapshot:
                base.update(strategy=snapshot.get('strategy'), group_revision=snapshot.get('group_revision'),
                            data_source=snapshot.get('data_source'), snapshot=snapshot)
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
            message = None
            if terminal['state'] == 'failed':
                message = '回测失败，请查看任务目录内的 run.log'
                if (read(directory/'request.json') or {}).get('group_id'):
                    message = '联合回测失败，请核对正式 DSB 标的、周期、交易日历和冻结版本，详见任务 run.log'
            return dict(state=terminal['state'], finished_at=terminal.get('finished_at'), message=message)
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
