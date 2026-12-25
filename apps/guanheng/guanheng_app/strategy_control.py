"""Direct durable idempotent strategy operations, CLI run discovery and current-run evidence."""
from collections import OrderedDict
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex, token_urlsafe
import sys
from threading import Lock, Thread
from time import monotonic, sleep, time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from strategies.host.drivers import (  # noqa: E402
    QmtProxyDriver,
    load_deployment_config,
    load_deployment_config_with_digest,
    resolve_deployment_path,
)
from strategies.host.manifest import group_instruments
from strategies.host.runner import extract_allocation_seeds  # noqa: E402

from .backtest_jobs import STRATEGY_ID, demo_manifest, discover, strategy_version
from .job_publication import atomic, digest, now, read
from .native_wt_monitor import StartNotSent, registration_snapshot
from .process_evidence import ProcessIdentityChanged, identity
from .run_admission import problem
from .strategy_manifest import GROUP_PATTERN, RunOptions


SESSION = 'guanheng_control_session'
TERMINAL = {'succeeded', 'failed'}
WEB_RESTART_REQUIRED = 'Web 启动配置已变化，请从观衡启动器重启 Guanheng Server'

PREVIEW_TTL_SECONDS = 120


def _mask_binding(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return f'{value[:2]}…{value[-2:]}' if len(value) > 4 else '••••'


class OperationRequest(BaseModel):
    """在线控制请求；预览与确认使用相同策略输入。"""
    model_config = ConfigDict(extra='forbid')
    group_id: str | None = Field(default=None, pattern=GROUP_PATTERN)  # 省略表示独立策略
    tab_id: UUID | None = None  # 浏览器页面实例；旧入口可省略
    preview_digest: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')  # 服务端一次性预览编号（兼容旧字段）
    action: Literal['start', 'stop']  # 启停动作
    operation_id: UUID  # 幂等键
    strategy: str | None = Field(default=None, pattern=STRATEGY_ID)  # 本机清单编号
    version: str | None = Field(default=None, max_length=64)  # 要求的可执行版本
    instruments: list[str] | None = None  # 交易标的
    benchmarks: list[str] | None = None  # 对照标的
    parameters: dict[str, bool | int | float | str | None] = Field(default_factory=dict)  # 清单字段覆盖
    overrides: dict[str, RunOptions] = Field(default_factory=dict, max_length=15)  # 本次组成员参数
    inventory_baseline: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')  # 持仓基线摘要
    inventory_quantities: dict[str, dict[str, StrictInt]] = Field(default_factory=dict, max_length=16)  # 按成员分配的接管数量
    expected_execution_mode: Literal['read_only', 'local_paper', 'qmt_counter'] | None = None  # 确认的执行方式
    expected_deployment_digest: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')  # 确认的部署摘要
    run_id: UUID | None = None  # 停止目标
    force_after: UUID | None = None  # 超时停止凭证

    @model_validator(mode='before')
    @classmethod
    def preview_alias(cls, values):
        if isinstance(values, dict) and 'preview_id' in values:
            values = values.copy()
            identifier = values.pop('preview_id')
            if values.setdefault('preview_digest', identifier) != identifier:
                raise ValueError('预览编号不一致')
        return values

    @model_validator(mode='after')
    def action_fields(self):
        if self.action == 'start':
            if self.run_id is not None or self.force_after is not None:
                raise ValueError('启动请求不得包含停止运行编号')
            return self
        if (
            self.action == 'stop'
            and self.group_id is not None
            and not self.overrides
            and self.preview_digest is None
            and self.run_id is not None
            and self.strategy is None
            and self.version is None
            and self.instruments is None
            and self.benchmarks is None
            and not self.parameters
            and self.inventory_baseline is None
            and not self.inventory_quantities
            and self.expected_execution_mode is None
            and self.expected_deployment_digest is None
        ):
            return self
        raise ValueError('停止请求须提供本次运行编号且不得附带启动参数')


class PreviewRequest(OperationRequest):
    """只读预检；编号不进入操作历史。"""
    action: Literal['start'] = 'start'  # 预览仅允许启动
    operation_id: UUID = Field(default_factory=uuid4)  # 兼容已携带编号的调用者
    preview_digest: None = None  # 预览阶段由服务端发放凭证


def _timestamp(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    if type(value) in (int, float):
        return float(value)
    raise ValueError('Invalid runtime timestamp')


def _run_identifier(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = UUID(value)
        return value if value in (parsed.hex, str(parsed)) else None
    except ValueError:
        return None


class TargetConflict(ValueError):
    """Process ownership differs from the recorded WatchDog launch."""


class StrategyControl:
    def __init__(self, settings, monitor, admission, runtime_probe=None, *, runs_root=None, config_version=None):
        self.settings, self.monitor, self.admission = settings, monitor, admission
        self.runtime_probe = runtime_probe
        self.strategy_root = Path(settings.strategy_root)
        self.runs_root = Path(runs_root).resolve() if runs_root else None
        self.config_version = config_version
        self.group_lock = Lock()
        self.memory_lock = Lock()
        self.sessions = OrderedDict()
        self.previews = OrderedDict()
        self.heartbeats = {}
        self.last_current = None
        self.dispatching = set()
        self.groups = None
        self._driver = QmtProxyDriver(_REPO_ROOT)

    def for_group(self, group):
        if self.groups:
            return self.groups.select(group)
        if not self.monitor or self.monitor.bound_group() != group:
            raise problem(403, 'group_denied', '未授权此策略组')
        return self

    def version(self):
        value = self.config_version() if callable(self.config_version) else self.config_version
        if self.config_version is None:
            value = os.environ.get('GUANHENG_CONFIG_VERSION', '')
        try:
            return int(value) if int(value) > 0 else None
        except (ValueError, TypeError):
            return None

    def restart_required(self, version):
        return version is None and callable(self.config_version)

    def authorized(self, group):
        try:
            return bool(self.monitor and self.monitor.control_enabled() and self.monitor.bound_group() == group)
        except (OSError, RuntimeError, TimeoutError, ValueError, KeyError):
            raise problem(503, 'monitor_unavailable', '无法核对 WT 监控授权') from None

    def session(self, request, response=None):
        managed_session = getattr(request.state, 'user_session_id', None)
        if managed_session is not None:
            if not request.state.user_session_valid():
                raise problem(401, 'session_required', '观衡会话已失效，请重新登录')
            return managed_session
        value = request.cookies.get(SESSION)
        with self.memory_lock:
            expired = [key for key, expiry in self.sessions.items() if expiry < monotonic()]
            for key in expired:
                self.sessions.pop(key, None)
            if value in self.sessions:
                return value
            if response is None:
                raise problem(403, 'session_required', '本机控制会话已失效，请重新打开控制页面')
            value = token_urlsafe(32)
            self.sessions[value] = monotonic() + 8 * 3600
            if len(self.sessions) > 256:
                self.sessions.popitem(last=False)
        response.set_cookie(
            SESSION,
            value,
            max_age=8 * 3600,
            httponly=True,
            samesite='strict',
            secure=request.url.scheme == 'https',
            path='/v1/ui/strategy-control',
        )
        return value

    def inspect_static_deployment(self, manifest) -> tuple[dict | None, str | None]:
        """读取 online.local.json 静态部署目标摘要（供页面卡片直接展示，不发起阻塞预检）。"""
        try:
            dep_path = resolve_deployment_path(
                strategy_folder=manifest.folder,
                strategy_root=self.strategy_root,
            )
            dep_cfg, dep_digest = load_deployment_config_with_digest(dep_path)
        except (FileNotFoundError, OSError, ValueError):
            return None, '请先配置本机 online.local.json'

        raw_writable = bool(dep_cfg.get('enable_execution', False))
        if getattr(manifest, 'read_only', False) and raw_writable:
            return None, '此示例只用于观察，请关闭 online.local.json 中的 enable_execution'
        if getattr(manifest, 'runtime', 'python') == 'wtgo':
            from strategies.host.wtgo_runtime import resolve_wt_runtime_dir, resolve_wtgo_binary

            try:
                resolve_wtgo_binary(_REPO_ROOT)
            except FileNotFoundError:
                return None, '未找到已编译的 wtgo 策略宿主，请先运行 python scripts/project_support/wtgo_build.py 或 scripts\\build.cmd wtgo'
            try:
                resolve_wt_runtime_dir(
                    _REPO_ROOT,
                    deployment_path=dep_path,
                    deployment_cfg=dep_cfg,
                    kind='online',
                    prefer_deployment=True,
                )
            except FileNotFoundError as exc:
                return None, f'未找到包含在线 WtPorter 的 ABI-12 原生运行包：{exc}'
        writable = raw_writable and not getattr(manifest, 'read_only', False)
        masked_binding = _mask_binding(dep_cfg.get('binding_id'))
        declared_route = dep_cfg.get('trade_route') if dep_cfg.get('trade_route') in ('local_paper', 'qmt_counter') else None
        if not writable:
            exec_mode = 'read_only'
            env = 'simulation' if declared_route == 'local_paper' else ('live' if declared_route == 'qmt_counter' else None)
        else:
            exec_mode = declared_route
            env = 'simulation' if declared_route == 'local_paper' else ('live' if declared_route == 'qmt_counter' else None)
        return dict(
            enable_execution=writable,
            execution_mode=exec_mode,
            trade_route=declared_route,
            binding_id=masked_binding,
            account_environment=env,
            deployment_digest=dep_digest,
        ), None

    def _compute_scope_runtime_base(self, values: dict) -> Path:
        if self.runs_root is None:
            raise problem(503, 'runs_unconfigured', '未配置策略运行状态目录 runs_root')
        base = self.runs_root.parent / 'strategy-runtime'
        if values.get('portfolio_uid'):
            base = base / 'groups' / values['portfolio_uid']
        return base / values['strategy']

    def _allocation_preview(self, sdk, expected, generation, values, seeds, config, info):
        """只读复用分账快照，已有账本时沿用原归属。"""
        from strategies.host.runner import _ensure_strategies_on_path
        from strategies.host.adapters import wt_code_to_qmt_symbol
        from strategies.runtime_paths import has_allocation
        _ensure_strategies_on_path(_REPO_ROOT)
        from paper_allocation import snapshot, Allocation
        from account_ledger import initial_mills

        if self.runs_root is None:
            raise ValueError('未配置策略运行目录 runs_root')
        obs = snapshot(sdk, expected, generation)
        if obs['available'] is None:
            raise ValueError('账户可用资金未知')
        live = expected['active_trade_route'] == 'qmt_counter'
        required = sum(initial_mills(amount) for _, amount in seeds)
        cash = dict(available_cash=obs['available'] / 1000, required_cash=required / 1000,
                    cash_shortfall=max(0, required - obs['available']) / 1000)
        existing = has_allocation(self.runs_root.parent, expected)
        universe = {wt_code_to_qmt_symbol(code) for code in group_instruments(values)}
        if existing:
            rows = [dict(symbol=symbol, quantity=qty, sellable=obs['sellable'][symbol], parts=[])
                    for symbol, qty in obs['positions'].items()]
            return dict(status='existing', **cash, holdings=rows,
                        requires_inventory=False)
        t0 = ((config.get('live_allocation_rules') or {}).get('t0_etfs') or ()) if live else info.account.paper_rules.t0_etfs
        plan = Allocation.opening_inventory(obs, dict(seeds), {}, universe, t0, live)
        rows = [row for row in plan['holdings'] if row['quantity']]
        return dict(status='ready', **cash, holdings=rows,
                    inventory_baseline=plan['baseline'], requires_inventory=any(row['parts'] for row in rows))

    def probe_deployment_target(
        self,
        manifest,
        values: dict,
        allocation_seeds: list[list[str]] | None,
        *,
        strict: bool = False,
        preview: bool = False,
    ) -> dict:
        """解析部署配置并在可能时向驱动探测实时五元组与恢复目录（不生成 expected.json）。

        strict=False 用于页面只读展示（Proxy 离线时回退 unverified 不打挂界面）；
        strict=True 用于启动提交与 WatchDog 登记，无法核验真实目标时严格 fail-closed。
        """
        try:
            dep_path = resolve_deployment_path(
                strategy_folder=manifest.folder,
                strategy_root=self.strategy_root,
            )
            dep_cfg, dep_digest = load_deployment_config_with_digest(dep_path)
        except (FileNotFoundError, OSError, ValueError) as exc:
            raise problem(409, 'deployment_missing', '请先配置本机 online.local.json') from exc

        writable = bool(dep_cfg.get('enable_execution', False))
        if getattr(manifest, 'read_only', False) and writable:
            raise problem(422, 'read_only_strategy', '此示例只用于观察，请关闭在线交易执行')

        scope_base = self._compute_scope_runtime_base(values)

        if callable(self.runtime_probe):
            probed = self.runtime_probe(manifest, dep_path, dep_cfg, values)
            if isinstance(probed, dict):
                exec_mode = probed.get('execution_mode') or ('read_only' if not writable else 'unverified')
                if strict and writable and exec_mode == 'unverified':
                    raise problem(503, 'proxy_probe_failed', '无法核验当前交易路由与账户身份，已阻断启动')
                rec_id = probed.get('recovery_id') or sha256(f'{dep_digest}:{exec_mode}'.encode()).hexdigest()
                pin = probed.get('automation_pin')
                if pin is None and exec_mode in ('read_only', 'local_paper'):
                    pin = digest([exec_mode, rec_id, dep_digest])
                return dict(
                    execution_mode=exec_mode,
                    recovery_id=rec_id,
                    runtime_dir=scope_base / rec_id,
                    automation_pin=pin,
                    writable=writable,
                    deployment_digest=dep_digest,
                    expected_identity=probed.get('expected_identity'),
                    allocation_preview=probed.get('allocation_preview'),
                )

        # 若配置了连接证书包，尝试快速调用驱动的 GetRuntimeInfo 以解析精确 recovery_id 与路由身份
        has_proxy_bundle = bool(dep_cfg.get('client') and dep_cfg.get('binding_id'))
        if has_proxy_bundle:
            try:
                from contextlib import ExitStack, closing
                import importlib.util
                from tempfile import TemporaryDirectory

                from strategies.host.drivers import IDENTITY_FIELDS, canonical_digest
                from strategies.runtime_paths import ledger_digest, recovery_id as calc_recovery_id

                client_path = self._driver.locate(dep_path, dep_cfg, 'client')
                proxy_cfg, _client_id = self._driver._load_proxy_bundle(client_path)
                stubs_path = self._driver.locate(dep_path, dep_cfg, 'stubs') if dep_cfg.get('stubs') else None
                mock_sdk_file = (stubs_path / 'sdk/python_client.py') if stubs_path else None

                with ExitStack() as probe_stack, TemporaryDirectory() as probe_dir:
                    if mock_sdk_file and mock_sdk_file.is_file():
                        spec = importlib.util.spec_from_file_location('_gh_probe_sdk', mock_sdk_file)
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        resolved_client = Path(probe_dir) / 'client.json'
                        resolved_client.write_text(json.dumps(proxy_cfg), encoding='utf-8')
                        sdk = probe_stack.enter_context(closing(mod.Client(resolved_client)))
                        from time import time as _time
                        from types import SimpleNamespace

                        req_obj = SimpleNamespace()
                        before = _time()
                        info = sdk.reference.GetRuntimeInfo(
                            req_obj,
                            timeout=min(getattr(sdk, 'timeout', 2.0), 3.0),
                        )
                        after = _time()
                    else:
                        sdk = self._driver._open_sdk(dep_path, dep_cfg, proxy_cfg, Path(probe_dir), probe_stack)
                        info, before, after = self._driver._query_runtime_info(sdk, timeout=3.0)

                    try:
                        expected, generation, _ = self._driver.verify_runtime_info_response(
                            info, before, after, dep_cfg, writable
                        )
                    except ValueError as exc:
                        # A ready gateway with a committed, incompatible identity
                        # must not be treated as a transient connection failure.
                        if strict and info.agent_ready and info.HasField('account') and info.account.route_committed:
                            raise problem(409, 'execution_target_changed', 'Proxy 身份或执行条件与部署不符，请重新核实') from exc
                        raise
                    allocation = None
                    if preview and allocation_seeds:
                        try:
                            allocation = self._allocation_preview(sdk, expected, generation, values,
                                                                  allocation_seeds, dep_cfg, info)
                        except Exception:
                            allocation = dict(status='error', error='无法核实分账资金与持仓，请核对代理、冻结和未结委托')
                identity_digest = canonical_digest([1, *(expected[k] for k in IDENTITY_FIELDS)])
                scope_digest = ledger_digest(expected) if allocation_seeds else identity_digest
                rec_id = calc_recovery_id(scope_digest, proxy_cfg)
                exec_mode = expected['active_trade_route'] if writable else 'read_only'
                pin = (
                    digest([1, *(expected[k] for k in IDENTITY_FIELDS), rec_id, dep_digest])
                    if writable
                    else digest(['read_only', rec_id, dep_digest])
                )
                return dict(
                    execution_mode=exec_mode,
                    recovery_id=rec_id,
                    runtime_dir=scope_base / rec_id,
                    automation_pin=pin,
                    writable=writable,
                    deployment_digest=dep_digest,
                    expected_identity=expected,
                    allocation_preview=allocation,
                )
            except HTTPException:
                raise
            except Exception:
                pass

        if strict and (has_proxy_bundle or writable):
            raise problem(503, 'proxy_probe_failed', '无法连接 QMT Proxy 核验当前交易路由与账户身份，已阻断启动')

        exec_mode = 'read_only' if not writable else 'unverified'
        fallback_rec = sha256(f'fallback:{dep_digest}:{values["strategy"]}'.encode()).hexdigest()
        pin = digest(['read_only', dep_digest]) if not writable else None
        return dict(
            execution_mode=exec_mode,
            recovery_id=fallback_rec,
            runtime_dir=scope_base / fallback_rec,
            automation_pin=pin,
            writable=writable,
            deployment_digest=dep_digest,
            expected_identity=None,
        )

    def _operation_path(self, identifier):
        if self.admission.root is None:
            raise problem(503, 'control_unconfigured', '未配置启停操作记录目录')
        return self.admission.root / 'operations' / (UUID(identifier).hex + '.json')

    def records(self):
        if self.admission.root is None:
            return []
        try:
            with self.admission.lock:
                return [read(path) for path in (self.admission.root / 'operations').glob('*.json')]
        except (OSError, ValueError) as error:
            raise problem(503, 'operations_unverified', '无法核实已受理启停操作') from error

    @staticmethod
    def public(value):
        return {
            key: value[key]
            for key in (
                'operation_id',
                'action',
                'group_id',
                'run_id',
                'state',
                'message',
                'accepted_at',
                'updated_at',
                'stop_timeout',
            )
            if key in value
        }

    def _record(self, value, **updates):
        result = dict(value, updated_at=now())
        result.update(updates)
        target = self._operation_path(value['operation_id'])
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic(target, result)
        return result

    def _registration(self, deadline):
        if self.monitor is None:
            return dict(group_id=None, registered=False, running=False)
        return self.monitor.registration(deadline)

    def _runtime(self, identifier, registration):
        if self.runs_root is None:
            return None, False, False
        path = self.runs_root / identifier / 'status.json'
        if path.resolve() != path:
            raise ValueError('Runtime status path changed')
        with self.memory_lock:
            previous = self.heartbeats.get(identifier)
        marker_path = path.with_name('process.json')
        if marker_path.resolve() != marker_path:
            raise TargetConflict('Process evidence path changed')
        marker = read(marker_path)
        if marker is not None and marker.get('run_id') != identifier:
            raise TargetConflict('Process evidence belongs to another run')
        try:
            report = read(path)
            if report is not None and report.get('run_id') != identifier:
                raise TargetConflict('Runtime run id changed')
        except TargetConflict:
            raise
        except (OSError, ValueError):
            if previous is None and marker is None:
                raise
            report = None
        evidence = [item for item in (marker, report) if item is not None]
        witnesses = [(item['pid'], item['process_created']) for item in evidence]
        if previous:
            witnesses.append(previous[2])
        if not witnesses:
            if registration.get('pid') or (
                registration.get('snapshot', {}).get('digest') and not registration.get('not_dispatched')
            ):
                return None, None, False
            return None, False, False
        pid, created = witnesses[0]
        if type(pid) is not int or not 0 < pid < 2**31 or not isinstance(created, str) or not created:
            raise TargetConflict('Invalid runtime identity')
        if any(witness != witnesses[0] for witness in witnesses):
            raise TargetConflict('Process and heartbeat disagree')
        if registration.get('pid') not in (None, 0, pid):
            raise TargetConflict('WatchDog and strategy process disagree')
        try:
            matches = identity(pid, expected_created=created, raise_on_mismatch=True) is not None
        except ProcessIdentityChanged as exc:
            if registration.get('running') is not False:
                raise TargetConflict('Runtime process identity has changed') from exc
            matches = False
        if registration.get('running') is False and not matches:
            if report is not None and report.get('runtime_state') == 'failed':
                failed_summary = {
                    key: report[key]
                    for key in ('runtime_state', 'execution_mode', 'initialization', 'error_code', 'message', 'heartbeat_at')
                    if key in report
                }
                return failed_summary, False, False
            if report and report.get('runtime_state') == 'stopping':
                if report.get('daily_stop') is True:
                    return {'daily_stop': True}, False, False
                if report.get('stop_ready') is True and report.get('stop_operation_id'):
                    return {'stop_operation_id': report['stop_operation_id']}, False, False
            return None, False, False
        if report is None:
            if previous:
                raise ValueError('Unreadable heartbeat')
            return None, matches, False
        sequence = report['sequence']
        heartbeat = _timestamp(report['heartbeat_at'])
        if type(sequence) is not int or sequence < 0 or not time() - 365 * 86400 <= heartbeat <= time() + 5:
            raise ValueError('Invalid runtime evidence')
        with self.memory_lock:
            previous = self.heartbeats.get(identifier)
            if previous and (pid, created) != previous[2]:
                raise TargetConflict('Runtime process incarnation changed')
            if previous and sequence < previous[0]:
                raise ValueError('Runtime sequence or process incarnation changed')
            observed = previous[1] if previous and previous[0] == sequence else monotonic() - max(0, time() - heartbeat)
            self.heartbeats[identifier] = (sequence, observed, (pid, report['process_created']))
            if len(self.heartbeats) > 64:
                oldest = next(iter(self.heartbeats))
                if oldest != identifier:
                    self.heartbeats.pop(oldest, None)
        summary = {
            key: report[key]
            for key in (
                'runtime_state',
                'execution_mode',
                'initialization',
                'market',
                'decision',
                'trade_channel',
                'trade_channel_reason',
                'last_market_at',
                'last_decision_at',
                'heartbeat_at',
                'sequence',
                'launch_source',
                'error_code',
                'message',
            )
            if key in report
        }
        return summary, matches, monotonic() - observed < 15

    def discover_all_live_cli_runs(self) -> list[dict]:
        """不依赖 WatchDog 在线状态，全量扫描 <state_root>/strategy-runtime 下所有存活的 CLI 直跑进程。"""
        if self.runs_root is None:
            return []
        rt_root = self.runs_root.parent / 'strategy-runtime'
        if not rt_root.is_dir():
            return []

        candidates: list[Path] = []
        candidates.extend(sorted(rt_root.glob('*/current-run.json')))
        grp_root = rt_root / 'groups'
        if grp_root.is_dir():
            candidates.extend(sorted(grp_root.glob('*/*/current-run.json')))

        seen_runs: set[str] = set()
        live_runs: list[dict] = []
        for ptr_path in candidates:
            try:
                if ptr_path.resolve() != ptr_path:
                    continue
                ptr = read(ptr_path)
                if not isinstance(ptr, dict):
                    continue
                run_id = _run_identifier(ptr.get('run_id'))
                if not run_id or run_id in seen_runs:
                    continue
                report, alive, fresh = self._runtime(run_id, {'running': False})
            except (OSError, ValueError, KeyError, TypeError, TargetConflict):
                continue
            if not alive:
                continue
            seen_runs.add(run_id)
            rt_state = (report or {}).get('runtime_state')
            state = (
                'starting'
                if (fresh and rt_state == 'starting')
                else (
                    'running'
                    if (fresh and rt_state != 'failed')
                    else ('awaiting_report' if report is None else 'unknown')
                )
            )
            live_runs.append(
                dict(
                    group_id=ptr.get('group_id'),
                    run_id=run_id,
                    state=state,
                    observed_at=now(),
                    launch_source=ptr.get('launch_source', 'cli'),
                    strategy_id=ptr.get('strategy_id'),
                    strategy_version=ptr.get('strategy_version'),
                    execution_mode=ptr.get('execution_mode') or (report or {}).get('execution_mode'),
                    settings=ptr.get('settings'),
                    report=report,
                    started_at=str(ptr.get('started_at') or ''),
                )
            )
        return live_runs

    def _discover_cli_run(self, group_id: str | None) -> dict | None:
        """扫描 <state_root>/strategy-runtime 下属于当前策略组（或主组顶层单策略）的 CLI 直跑进程。"""
        if self.runs_root is None:
            return None
        rt_root = self.runs_root.parent / 'strategy-runtime'
        if not rt_root.is_dir():
            return None

        candidates: list[Path] = []
        saved_row = self.groups.rows().get(group_id) if (self.groups and group_id) else None
        if saved_row and isinstance(saved_row.get('uid'), str):
            grp_dir = rt_root / 'groups' / saved_row['uid']
            if grp_dir.is_dir():
                candidates.extend(sorted(grp_dir.glob('*/current-run.json')))
        is_primary = self.groups is None or not group_id or group_id == self.groups.primary()
        if is_primary:
            candidates.extend(sorted(rt_root.glob('*/current-run.json')))

        best_live = None
        best_stopped = None
        for ptr_path in candidates:
            try:
                if ptr_path.resolve() != ptr_path:
                    continue
                ptr = read(ptr_path)
                if not isinstance(ptr, dict):
                    continue
                ptr_group = ptr.get('group_id')
                if ptr_group is not None and group_id is not None and ptr_group != group_id:
                    continue
                if ptr_group is None and not is_primary:
                    continue
                run_id = _run_identifier(ptr.get('run_id'))
                if not run_id:
                    continue
                report, alive, fresh = self._runtime(run_id, {'running': False})
            except (OSError, ValueError, KeyError, TypeError, TargetConflict):
                continue

            started_at = str(ptr.get('started_at') or '')
            rt_state = (report or {}).get('runtime_state')
            entry_info = dict(
                run_id=run_id,
                launch_source=ptr.get('launch_source', 'cli'),
                strategy_id=ptr.get('strategy_id'),
                strategy_version=ptr.get('strategy_version'),
                execution_mode=ptr.get('execution_mode') or (report or {}).get('execution_mode'),
                settings=ptr.get('settings'),
                started_at=started_at,
                report=report,
            )
            if alive:
                entry_info['state'] = (
                    'starting'
                    if (fresh and rt_state == 'starting')
                    else (
                        'running'
                        if (fresh and rt_state != 'failed')
                        else ('awaiting_report' if report is None else 'unknown')
                    )
                )
                if best_live is None or started_at >= best_live['started_at']:
                    best_live = entry_info
            elif ptr.get('launch_source') == 'cli' and (ptr_group == group_id or (ptr_group is None and is_primary)):
                entry_info['state'] = 'stopped'
                try:
                    st_p = self.runs_root / run_id / 'status.json'
                    entry_info['mtime'] = st_p.stat().st_mtime if st_p.is_file() else ptr_path.stat().st_mtime
                except OSError:
                    entry_info['mtime'] = 0.0
                if report and report.get('runtime_state') == 'failed' and report.get('message'):
                    entry_info['last_error'] = report['message']
                if best_stopped is None or (entry_info['mtime'], started_at) >= (best_stopped['mtime'], best_stopped['started_at']):
                    best_stopped = entry_info

        return best_live or best_stopped

    def current_run(self, deadline, *, reconcile=True):
        current = dict(
            group_id=self.monitor.bound_group() if self.monitor else None,
            run_id=None,
            state='unknown',
            observed_at=None,
            strategy_id=None,
            strategy_version=None,
        )
        try:
            registration = self._registration(deadline)
            current['group_id'] = registration['group_id']
            current['observed_at'] = now()
            snapshot = registration.get('snapshot')
            running = registration['running']
            if not registration['registered']:
                current['state'] = 'unregistered'
            elif snapshot is not None:
                settings = snapshot['settings']
                identifier = _run_identifier(snapshot.get('run_id'))
                current.update(
                    run_id=identifier,
                    strategy_id=settings.get('strategy'),
                    strategy_version=snapshot.get('strategy_version'),
                    settings=settings,
                )
                if identifier is not None:
                    try:
                        if 'digest' in snapshot:
                            recorded = [
                                row
                                for row in self.records()
                                if row
                                and row['action'] == 'start'
                                and row['group_id'] == current['group_id']
                                and row['run_id'] == identifier
                            ]
                            if len(recorded) != 1 or recorded[0].get('registration_digest') != snapshot['digest']:
                                raise TargetConflict('WatchDog registration differs from the accepted run')
                        report, alive, fresh = self._runtime(identifier, registration)
                    except TargetConflict:
                        current['target_conflict'] = True
                        raise
                    if report is not None and report.get('runtime_state') == 'failed':
                        current['report'] = report
                        if report.get('message'):
                            current['last_error'] = report['message']
                        if not alive:
                            current['state'] = 'stopped'
                    elif running is False and alive is False:
                        current['state'] = 'stopped'
                        if report and report.get('daily_stop'):
                            current['daily_stop'] = True
                        if report and report.get('stop_operation_id'):
                            current['stop_operation_id'] = report['stop_operation_id']
                    elif running is True and report is None:
                        current['state'] = 'awaiting_report'
                    elif running is True and alive and fresh:
                        current.update(
                            state='starting' if report.get('runtime_state') == 'starting' else 'running',
                            report=report,
                            execution_mode=report.get('execution_mode'),
                            launch_source=report.get('launch_source', 'watchdog'),
                        )
                    elif report is not None:
                        current['last_report_at'] = report.get('heartbeat_at')
                elif running is False:
                    current['state'] = 'stopped'
            elif running is True:
                current['state'] = 'awaiting_report'

            # 当 WatchDog 无活动运行进程时，合并检查 <state_root>/strategy-runtime 下的 CLI 直跑进程
            if current['state'] in ('unregistered', 'stopped'):
                cli_run = self._discover_cli_run(current['group_id'])
                use_cli = False
                if cli_run is not None:
                    if cli_run['state'] != 'stopped' or current['state'] == 'unregistered' or not current.get('run_id'):
                        use_cli = True
                    else:
                        try:
                            wd_dir = self.runs_root / current['run_id']
                            wd_st = wd_dir / 'status.json'
                            wd_mtime = wd_st.stat().st_mtime if wd_st.is_file() else (wd_dir.stat().st_mtime if wd_dir.exists() else 0.0)
                            use_cli = cli_run.get('mtime', 0.0) >= wd_mtime
                        except OSError:
                            use_cli = False
                if use_cli:
                    current.update(
                        run_id=cli_run['run_id'],
                        state=cli_run['state'],
                        launch_source=cli_run['launch_source'],
                        strategy_id=cli_run['strategy_id'],
                        strategy_version=cli_run['strategy_version'],
                        execution_mode=cli_run['execution_mode'],
                        settings=cli_run['settings'],
                    )
                    if cli_run.get('report'):
                        current['report'] = cli_run['report']
                    if cli_run.get('last_error'):
                        current['last_error'] = cli_run['last_error']

            with self.memory_lock:
                self.last_current = dict(current)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError):
            cli_fallback = None if current.get('target_conflict') else self._discover_cli_run(current['group_id'])
            # WtMonSvr 失联时绝不用已退出的旧 CLI stopped 记录伪装为 stopped，仅在 CLI 进程仍活跃时采纳回退
            if cli_fallback is not None and cli_fallback.get('state') != 'stopped':
                current.update(
                    run_id=cli_fallback['run_id'],
                    state=cli_fallback['state'],
                    observed_at=now(),
                    launch_source=cli_fallback['launch_source'],
                    strategy_id=cli_fallback['strategy_id'],
                    strategy_version=cli_fallback['strategy_version'],
                    execution_mode=cli_fallback['execution_mode'],
                    settings=cli_fallback['settings'],
                )
                if cli_fallback.get('report'):
                    current['report'] = cli_fallback['report']
                if cli_fallback.get('last_error'):
                    current['last_error'] = cli_fallback['last_error']
            else:
                with self.memory_lock:
                    if self.last_current and current['observed_at'] is None:
                        current.update(self.last_current, observed_at=None)
                current['state'] = 'unknown'
        if reconcile:
            with self.admission.lock:
                operations = self._reconcile_operations(current)
            active = next(
                (
                    row
                    for row in operations
                    if row['group_id'] == current['group_id'] and row['state'] in ('accepted', 'running')
                ),
                None,
            )
            if active and current['state'] in ('unregistered', 'stopped', 'starting', 'awaiting_report', 'running'):
                current['state'] = 'starting' if active['action'] == 'start' else 'stopping'
                current['run_id'] = active['run_id']
        return current

    def _reconcile_operations(self, current):
        pending = []
        records = self.records()
        stops = {
            (r['group_id'], r['run_id'])
            for r in records
            if r and r['action'] == 'stop' and r['state'] != 'failed' and r.get('submitted')
        }
        for operation in records:
            if operation is None or operation['state'] in TERMINAL:
                continue
            if operation['group_id'] == current['group_id']:
                exact = current['run_id'] == operation['run_id']
                target = current['state']
                report_failed = (current.get('report') or {}).get('runtime_state') == 'failed'
                if exact and operation['action'] == 'start' and (report_failed or (current.get('last_error') and target == 'stopped')):
                    self._record(operation, state='failed', message=current.get('last_error') or '策略启动失败，请核对运行日志')
                    continue
                if exact and (
                    (
                        operation.get('submitted')
                        and operation['action'] == 'start'
                        and target in ('running', 'awaiting_report')
                        and not current.get('last_error')
                        and not report_failed
                    )
                    or (operation['action'] == 'stop' and target == 'stopped')
                ):
                    self._record(operation, state='succeeded', message=None)
                    continue
                if exact and operation.get('submitted') and operation['action'] == 'start' and target == 'starting':
                    pending.append(operation)
                    continue
                if operation['operation_id'] not in self.dispatching:
                    if (
                        exact
                        and target == 'stopped'
                        and operation['action'] == 'start'
                        and (
                            operation.get('acknowledged')
                            or current.get('last_error')
                            or (operation['group_id'], operation['run_id']) in stops
                        )
                    ):
                        self._record(
                            operation,
                            state='failed',
                            message=current.get('last_error') or '未确认启动成功，策略进程已退出',
                        )
                        continue
                    if operation['action'] == 'stop' and target != 'unknown' and not exact:
                        self._record(operation, state='failed', message='目标运行已切换，旧操作不再作用于当前进程')
                        continue
                    if not operation.get('submitted'):
                        self._record(operation, state='failed', message='Web 重启前尚未向 WatchDog 发出操作')
                        continue
                    if operation.get('submitted') and operation['state'] != 'unknown':
                        operation = self._record(operation, state='unknown', message='等待核实 WatchDog 执行结果')
            pending.append(operation)
        return pending

    def pending(self):
        return [self.public(row) for row in self.records() if row is not None and row['state'] not in TERMINAL]

    def _resolve(self, body, registration):
        available = registration.get('settings') or {}
        row = self.groups.rows().get(body.group_id) if self.groups else None
        if row and not body.strategy:
            available = dict(row.get('primary_settings', {}), strategy=row['strategy_id'])
        selected = body.strategy or available.get('strategy')
        if not selected:
            raise problem(404, 'target_required', '请选择启动目标')
        if selected not in discover(self.strategy_root):
            raise problem(409, 'strategy_required', '请选择已登记的可执行策略')
        try:
            manifest = demo_manifest(self.strategy_root, selected, 'online')
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise problem(409, 'strategy_unavailable', '当前策略版本缺少可执行的在线入口') from error
        version = strategy_version(manifest)
        requested_version = body.version
        if not requested_version and body.strategy is None:
            requested_version = (row or registration).get('strategy_version')
        if requested_version is not None and requested_version != version:
            raise problem(409, 'strategy_version_unavailable', '请求的策略版本当前不可执行', field='version')
        if body.strategy is None:
            overrides = RunOptions(
                instruments=available.get('instruments') if body.instruments is None else body.instruments,
                benchmarks=available.get('benchmarks') if body.benchmarks is None else body.benchmarks,
                parameters=dict(available.get('parameters', {}), **body.parameters),
            )
        else:
            overrides = RunOptions(
                instruments=body.instruments,
                benchmarks=body.benchmarks,
                parameters=body.parameters,
            )
        try:
            values = manifest.settings(overrides)
        except ValueError as error:
            raise problem(422, 'invalid_parameters', str(error), field='parameters') from error
        if self.groups:
            self.groups.attach(body.group_id, manifest, values, overrides=body.overrides)
        return manifest, version, values

    def _python(self):
        python = self.settings.online_python or sys.executable
        if not Path(python).is_absolute() or not Path(python).is_file() or not os.access(python, os.X_OK):
            raise ValueError('在线策略解释器无效，请检查 online_python')
        return python

    def replay(self, body):
        """在准入锁内按原请求查重，自动槽位属于结果而非用户输入。"""
        previous = read(self._operation_path(body.operation_id.hex))
        if previous:
            recorded = OperationRequest.model_validate(previous['request'])
            if body.model_dump() != recorded.model_dump():
                raise problem(409, 'operation_key_conflict', '操作编号已用于其他请求')
            return self.public(previous)

    def submit(self, body, session=None, *, automatic=False, expected_automation_pin=None,
               preview=False, candidate=None, original=None):
        key = body.operation_id.hex
        request = original or body
        request_data = request.model_dump(mode='json', exclude_none=False)
        if not preview:
            with self.admission.lock:
                previous = self.replay(request)
                if previous:
                    return previous
        if (self.groups and not automatic and request.group_id and body.action == 'start'
                and body.group_id not in self.groups.slots()):
            raise problem(403, 'group_denied', '请使用 WT 监控已授权的组合编号')
        if not self.authorized(body.group_id):
            raise problem(403, 'strategy_control_denied', '此实例未授权该组合启停')
        launch_plan = None
        if body.action == 'start':
            current = self.current_run(monotonic() + 3)
            if candidate and current['state'] != 'unregistered':
                raise problem(409, 'preview_changed', '授权槽已占用，请重新预览')
            manifest, version, values = self._resolve(body, current)
            if candidate:
                self.groups.attach(body.group_id, manifest, values, row=candidate)
            if current['state'] not in ('unregistered', 'stopped'):
                raise problem(409, 'group_running', '当前策略组状态须确认为未登记或已停止')
            try:
                python = self._python()
            except ValueError as exc:
                raise problem(409, 'python_unavailable', str(exc)) from exc
            if any(getattr(m, 'runtime', 'python') == 'wtgo' for m in manifest.member_manifests.values()):
                from strategies.host.wtgo_runtime import resolve_wt_runtime_dir, resolve_wtgo_binary

                try:
                    resolve_wtgo_binary(_REPO_ROOT)
                except FileNotFoundError as exc:
                    raise problem(409, 'wtgo_unavailable', str(exc)) from exc
                dep_p = None
                dep_c = None
                try:
                    dep_p = resolve_deployment_path(
                        strategy_folder=manifest.folder,
                        strategy_root=self.strategy_root,
                    )
                    dep_c = load_deployment_config(dep_p)
                except (FileNotFoundError, OSError, ValueError):
                    dep_p = dep_c = None
                try:
                    resolve_wt_runtime_dir(
                        _REPO_ROOT,
                        deployment_path=dep_p,
                        deployment_cfg=dep_c,
                        kind='online',
                        prefer_deployment=(dep_p is not None and dep_c is not None),
                    )
                except FileNotFoundError as exc:
                    raise problem(409, 'wtgo_unavailable', str(exc)) from exc
            scope_prefix = values.get('portfolio_uid') or body.group_id
            try:
                allocation_seeds = extract_allocation_seeds(manifest, values, scope_prefix)
            except ValueError as exc:
                raise problem(422, 'invalid_allocation', str(exc), field='parameters') from exc
            inventory = body.inventory_quantities or body.inventory_baseline
            if inventory and not allocation_seeds:
                raise problem(422, 'invalid_inventory', '接管持仓需要启用分账')
            target_info = self.probe_deployment_target(manifest, values, allocation_seeds, strict=True, preview=preview)
            if (
                not preview and body.expected_execution_mode is not None
                and target_info['execution_mode'] != body.expected_execution_mode
            ):
                raise problem(
                    409,
                    'execution_target_changed',
                    f"实际部署执行方式已变为 {target_info['execution_mode']}，与页面确认的 {body.expected_execution_mode} 不符，请刷新重新确认",
                )
            if (
                not preview and body.expected_deployment_digest is not None
                and target_info.get('deployment_digest') != body.expected_deployment_digest
            ):
                raise problem(
                    409,
                    'execution_target_changed',
                    '本机部署配置 online.local.json 已在确认后发生变化，请刷新重新确认后再启动',
                )
            if (
                expected_automation_pin is not None
                and target_info.get('automation_pin') != expected_automation_pin
            ):
                raise problem(
                    409,
                    'automation_pin_changed',
                    '账户或部署目标在定时启动前已变化，已阻断自动拉起',
                )
            if allocation_seeds:
                mode = target_info['execution_mode']
                if not preview and mode == 'qmt_counter' and body.expected_execution_mode != mode:
                    # 旧页面只会请求仿真分账，不可因部署切换而静默启动实盘。
                    raise problem(409, 'execution_target_changed', '请在页面确认实盘分账目标后启动')
                paper_only = any(m.position_policy == 'paper_allocation' for m in manifest.member_manifests.values())
                if mode != 'local_paper' and (mode != 'qmt_counter' or paper_only):
                    raise problem(409, 'allocation_route_mismatch', '分账需要可写交易通道，仿真专用策略仅支持本地仿真')
            live = [item.get('group_id') or '命令行独立进程' for item in self.discover_all_live_cli_runs()
                    if item['strategy_id'] == values['strategy']]
            if (not preview and request.group_id is None and not automatic
                    and any(group != body.group_id for group in live)):
                raise problem(409, 'cli_running', '同策略已有命令行进程，请先停止或选择原组合')
            launch_plan = dict(
                manifest=manifest,
                version=version,
                values=values,
                python=python,
                target_info=target_info,
                config_version=self.version(),
                automatic=automatic,
            )
            if preview or body.preview_digest:
                pin_version = launch_plan['config_version']
                pin = digest([session, str(body.tab_id), request.group_id, body.group_id, bool(candidate), version, values, pin_version,
                              {key: item.data for key, item in manifest.member_manifests.items()},
                              target_info['execution_mode'], target_info['deployment_digest'],
                              target_info['recovery_id'], target_info.get('automation_pin')])
                if preview:
                    static, reason = self.inspect_static_deployment(manifest)
                    if reason or static['deployment_digest'] != target_info['deployment_digest']:
                        raise problem(409, 'deployment_changed', reason or '部署已变化，请重新预览')
                    allocation = target_info.get('allocation_preview')
                    if allocation_seeds and not allocation:
                        allocation = dict(status='error', error='代理未提供分账账户快照')
                    identifier = token_hex(32)
                    with self.admission.lock:
                        self.admission.require_open()
                        if self.restart_required(pin_version):
                            raise problem(409, 'web_restart_required', WEB_RESTART_REQUIRED)
                        if any(row['group_id'] == body.group_id for row in self.pending()):
                            raise problem(409, 'operation_pending', '策略组仍有未决操作')
                        if self.groups:
                            self.groups.submitted(body, launch_plan, identifier, automatic, candidate=candidate, preview=True)
                        self.previews[identifier] = (pin, monotonic() + PREVIEW_TTL_SECONDS, candidate, allocation)
                        if len(self.previews) > 256:
                            self.previews.popitem(last=False)
                    return dict(static, group_id=body.group_id, strategy_version=version,
                                preview_id=identifier, expires_at=int(time()) + PREVIEW_TTL_SECONDS,
                                effective=values, preview_digest=identifier, live_groups=live,
                                allocation_preview=allocation,
                                execution_mode=target_info['execution_mode'],
                                conditions=dict(writable=target_info['writable'], allocation=bool(allocation_seeds)))
            if inventory:
                values['inventory'] = dict(instruments=group_instruments(values), baseline=body.inventory_baseline,
                                           quantities=body.inventory_quantities)

        with self.admission.lock:
            previous = self.replay(request)
            if previous:
                return previous
            existing = [row for row in self.pending() if row['group_id'] == body.group_id]
            if body.action == 'start':
                self.admission.require_open()
                version_num = self.version()
                if body.preview_digest:
                    credential = self.previews.get(body.preview_digest)
                    if not credential or credential[1] <= monotonic():
                        raise problem(409, 'preview_expired', '预览已过期或已使用，请重新预览')
                    if credential[0] != pin or version_num != pin_version:
                        raise problem(409, 'preview_changed', '会话、标签页、策略或交易目标已变化，请重新预览')
                    allocation = credential[3]
                    if allocation and allocation.get('status') == 'error':
                        raise problem(409, 'allocation_unverified', allocation['error'])
                    if (inventory or (allocation and allocation.get('requires_inventory'))) and (
                            not body.inventory_baseline or body.inventory_baseline != (allocation or {}).get('inventory_baseline')):
                        raise problem(409, 'preview_changed', '持仓基线已变化，请重新预览')
                if self.restart_required(version_num):
                    raise problem(409, 'web_restart_required', WEB_RESTART_REQUIRED)
                if self.runs_root is None:
                    raise problem(503, 'runs_unconfigured', '未配置策略运行目录 runs_root')
                if existing:
                    raise problem(409, 'operation_pending', '策略组仍有未决操作')
                run = uuid4().hex
                launch_plan['config_version'] = version_num
            else:
                if any(row['action'] == 'stop' and row['state'] in ('accepted', 'running') for row in existing):
                    raise problem(409, 'operation_pending', '同组停止操作仍待核实')
                run = body.run_id.hex
                if body.force_after and not any(
                    row['operation_id'] == body.force_after.hex
                    and row['action'] == 'stop'
                    and row['run_id'] == run
                    and row.get('stop_timeout')
                    for row in existing
                ):
                    raise problem(409, 'stop_not_timed_out', '本次运行没有对应的超时停止请求')
                if body.force_after:
                    accepted_start = any(
                        r and r['action'] == 'start' and r['run_id'] == run and r['group_id'] == body.group_id
                        for r in self.records()
                    )
                    if not accepted_start:
                        cur_probe = self.current_run(monotonic() + 2, reconcile=False)
                        if cur_probe.get('launch_source') == 'cli':
                            raise problem(
                                409,
                                'cli_force_stop_unsupported',
                                'CLI 直跑进程不支持远程强制结束，请在终端核实进程与在挂委托后手工处理',
                            )
            operation = dict(
                operation_id=key,
                group_id=body.group_id,
                action=body.action,
                run_id=run,
                state='accepted',
                request=request_data,
                accepted_at=now(),
                submitted=False,
                execution_mode=launch_plan['target_info']['execution_mode'] if launch_plan else None,
            )
            if self.groups:
                previous_groups = self.groups.submitted(body, launch_plan, run, automatic, candidate=candidate)
            try:
                item = self._record(operation)
            except Exception:
                if self.groups and candidate:
                    self.groups.restore(previous_groups)
                raise
            if body.preview_digest:
                self.previews.pop(body.preview_digest, None)
            self.dispatching.add(key)
        Thread(target=self._execute, args=(item, launch_plan), daemon=False).start()
        return self.public(item)

    def _execute(self, item, launch_plan):
        try:
            with self.group_lock:
                with self.admission.lock:
                    item = self._record(item, state='running')
                deadline = monotonic() + 10
                if item['action'] == 'start':
                    self._start(item, launch_plan, deadline)
                else:
                    self._stop(item, deadline)
                current = self.current_run(deadline, reconcile=False)
                with self.admission.lock:
                    self.dispatching.discard(item['operation_id'])
                    self._reconcile_operations(current)
        except (OSError, ValueError, KeyError, LookupError, RuntimeError, HTTPException, TypeError) as error:
            with self.admission.lock:
                item = read(self._operation_path(item['operation_id'])) or item
                if item['state'] not in TERMINAL:
                    sent = bool(item.get('submitted')) and not isinstance(error, StartNotSent)
                    self._record(
                        item,
                        state='unknown' if sent else 'failed',
                        submitted=sent,
                        message=self._operation_error(error, sent),
                    )
        finally:
            with self.admission.lock:
                self.dispatching.discard(item['operation_id'])

    @staticmethod
    def _operation_error(error, submitted):
        if isinstance(error, HTTPException):
            detail = error.detail
            if isinstance(detail, dict):
                detail = detail.get('message')
            if isinstance(detail, str) and detail:
                return detail
        if submitted:
            return 'WatchDog 执行结果待核实，请按操作编号查询'
        if isinstance(error, StartNotSent):
            return str(error)
        if isinstance(error, LookupError) and str(error):
            return str(error)
        return '未能核实策略状态或启动条件，请重新核对'

    def _start(self, item, launch_plan, deadline):
        current = self.current_run(deadline, reconcile=False)
        if current['state'] not in ('unregistered', 'stopped'):
            raise LookupError('策略组当前状态尚未核实为已停止')
        if launch_plan['config_version'] != self.version():
            raise LookupError('策略配置已变化，请重新提交启动')

        manifest = launch_plan['manifest']
        version = launch_plan['version']
        python = launch_plan['python']
        target_info = launch_plan['target_info']
        runtime = target_info['runtime_dir']
        if runtime.resolve() != runtime:
            raise LookupError('本次运行的恢复目录发生变化')

        base_values = launch_plan['values']
        params_digest = digest(base_values)
        launch_target = dict(
            deployment_digest=target_info['deployment_digest'],
            execution_mode=target_info['execution_mode'],
            recovery_id=target_info['recovery_id'],
            automation_only=bool(launch_plan.get('automatic')),
            **(
                {'expected': target_info['expected_identity']}
                if target_info.get('expected_identity')
                else {}
            ),
        )
        values = dict(
            base_values,
            **({'group_id': item['group_id']} if 'portfolio_id' not in base_values else {}),
            **(
                {'strategy_root': str(self.strategy_root.resolve())}
                if getattr(manifest, 'uses_host_module', False)
                else {}
            ),
            runtime_dir=str(runtime),
            run_id=item['run_id'],
            strategy_version=version,
            config_version=launch_plan['config_version'],
            parameters_digest=params_digest,
            runs_root=str(self.runs_root),
            launch_source='scheduler' if launch_plan.get('automatic') else 'watchdog',
            launch_target=launch_target,
        )
        _, registration_digest = registration_snapshot(item['group_id'], values)
        (self.runs_root / item['run_id']).mkdir(parents=True, exist_ok=True)
        with self.admission.lock:
            if launch_plan['config_version'] != self.version():
                raise LookupError('策略配置已变化，请重新提交启动')
            self._record(
                item,
                submitted=True,
                registration_digest=registration_digest,
                parameters_digest=params_digest,
            )
        self.monitor.start_selected(deadline, item['group_id'], manifest, values, python)
        with self.admission.lock:
            saved = read(self._operation_path(item['operation_id']))
            if saved['state'] not in TERMINAL:
                self._record(saved, acknowledged=True)

    def _stop(self, item, deadline):
        current = self.current_run(deadline, reconcile=False)
        run = item['run_id']
        if current['run_id'] != run or current['group_id'] != item['group_id'] or current.get('target_conflict'):
            raise LookupError('目标运行无法核实或已切换，未发出停止请求，请刷新后重试')
        folder = self.runs_root / run if self.runs_root else None
        if folder and folder.resolve() != folder:
            raise LookupError('运行目录已变化，请核实目标')
        if not folder or not folder.is_dir():
            raise LookupError('无法核实本次运行目录，未发出停止请求')
        forced = (item.get('request') or {}).get('force_after')
        if forced:
            request = read(folder / 'stop-request.json')
            if request != dict(run_id=run, operation_id=UUID(forced).hex):
                raise LookupError('超时停止请求已变更，请重新核实')
        elif current['state'] != 'stopped':
            atomic(folder / 'stop-request.json', dict(run_id=run, operation_id=item['operation_id']))
        with self.admission.lock:
            self._record(item, submitted=True)
        if current['state'] == 'stopped':
            return
        if not forced:
            until = min(deadline - 2, monotonic() + 3)
            while monotonic() < until:
                try:
                    report = read(folder / 'status.json') or {}
                    if (
                        report.get('run_id') == run
                        and report.get('stop_ready') is True
                        and report.get('stop_operation_id') == item['operation_id']
                    ):
                        break
                except (OSError, ValueError):
                    pass
                sleep(0.05)
            else:
                with self.admission.lock:
                    self._record(
                        item,
                        submitted=True,
                        state='unknown',
                        stop_timeout=True,
                        message='停止超时，等待策略清理。未强制结束，请核实进程及在挂委托。',
                    )
                return
        verified = self.current_run(deadline, reconcile=False)
        if (
            verified.get('observed_at') is None
            or verified.get('target_conflict')
            or verified['run_id'] != run
            or verified['group_id'] != item['group_id']
        ):
            raise LookupError('无法复核正在停止的运行')
        if verified['state'] == 'stopped':
            return
        witness = read(folder / 'process.json') or read(folder / 'status.json') or {}
        pid = witness.get('pid')
        if (
            witness.get('run_id') != run
            or type(pid) is not int
            or pid <= 0
            or not witness.get('process_created')
        ):
            raise LookupError('策略进程身份未通过复核')
        try:
            still_alive = identity(pid, expected_created=witness['process_created'], raise_on_mismatch=True) is not None
        except ProcessIdentityChanged as exc:
            raise LookupError('策略进程身份已变化，拒绝向新进程发出停止信号') from exc
        if not still_alive:
            return

        accepted = next(
            (
                r
                for r in self.records()
                if r and r['action'] == 'start' and r['run_id'] == run and r['group_id'] == item['group_id']
            ),
            None,
        )
        if verified.get('launch_source') == 'cli' and accepted is None:
            # CLI 直跑进程在写出 stop_ready 后自行退出；绝不对 CLI 进程执行远程强杀，也不向未托管该运行的 WatchDog 发送 stopgrp
            if forced:
                raise LookupError('CLI 直跑进程不支持远程强制结束，请在终端核实进程与在挂委托后手工处理')
            wait_until = min(deadline, monotonic() + 3)
            while monotonic() < wait_until:
                if identity(pid, expected_created=witness['process_created']) is None:
                    return
                sleep(0.05)
            with self.admission.lock:
                self._record(
                    item,
                    submitted=True,
                    state='unknown',
                    stop_timeout=True,
                    message='CLI 进程已确认排空但尚未完成退出，请核实进程状态。',
                )
            return

        self.monitor.control(
            deadline,
            item['group_id'],
            'stop',
            expected_run=run,
            expected_digest=accepted.get('registration_digest') if accepted else None,
        )

    def operation(self, operation_id):
        key = self._operation_path(operation_id.hex)
        with self.admission.lock:
            result = read(key)
        if result is None:
            raise problem(404, 'operation_not_found', '未找到启停操作')
        if result['state'] not in TERMINAL:
            controller = self.groups.select(result['group_id']) if self.groups else self
            controller.current_run(monotonic() + 2)
            with self.admission.lock:
                result = read(key)
        return self.public(result)
