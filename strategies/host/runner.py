"""L3 统一运行时宿主（OnlineRunner 与 BacktestRunner）。"""
from __future__ import annotations

from contextlib import ExitStack, closing
import csv
from datetime import date
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
from threading import Condition, Event, Lock, Thread, Timer, current_thread, main_thread
from time import monotonic, sleep
import traceback
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from .account_locks import AccountBusyError
from .adapters import (
    AllocationBatchCoordinator,
    HostAwareStrategy,
    MemberOrderPort,
    build_managed_cta_adapter,
    build_managed_hft_adapter,
    strip_exright_suffix,
    wt_code_to_qmt_symbol,
)
from .drivers import (
    DriverSession,
    QmtProxyDriver,
    load_deployment_config,
    load_deployment_config_with_digest,
    require_live_automation_target,
    resolve_deployment_path,
)
from .manifest import (
    StrategyManifest,
    discover_strategies,
    instantiate_user_strategy,
    group_instruments,
    load_params_argument,
    normalize_slippage,
    resolve_saved_group,
)
from .process_identity import (
    atomic_write_json,
    canonical_digest,
    current_process_record,
    read_json,
    utc_now_iso,
)

SHANGHAI = ZoneInfo('Asia/Shanghai')


def _ensure_strategies_on_path(repo_root: Path) -> None:
    for rel in ('strategies', 'src/QmtAdapters'):
        target = str((repo_root / rel).resolve())
        if target not in sys.path:
            sys.path.insert(0, target)


def load_commodity_rules(commodities_path: Path) -> tuple[dict[str, dict], set[int]]:
    try:
        raw = read_json(commodities_path) or {}
    except UnicodeDecodeError:
        raw = json.loads(commodities_path.read_bytes().decode('gb18030')) or {}
    rules: dict[str, dict] = {}
    spot_lots: set[int] = set()
    for exchg, items in raw.items():
        if not isinstance(items, dict):
            continue
        for comm, info in items.items():
            if not isinstance(info, dict):
                continue
            key = f'{exchg}.{comm}'
            minlots = int(info.get('minlots', 1) or 1)
            lotstick = float(info.get('lotstick', 1) or 1)
            covermode = int(info.get('covermode', 0) or 0)
            trademode = int(info.get('trademode', 0) or 0)
            trade_disabled = trademode == 9
            is_spot = (
                comm in ('STK', 'ETF')
                or (covermode == 0 and exchg in ('SSE', 'SZSE'))
                or trademode in (1, 2)
            )
            rules[key] = dict(
                long_only=is_spot,
                minlots=minlots,
                lotstick=lotstick,
                covermode=covermode,
                trademode=trademode,
                trade_disabled=trade_disabled,
            )
            if is_spot:
                spot_lots.add(minlots)
    return rules, spot_lots


class _SessionLaunchShim:
    """为 PaperChannel 提供与 online_runtime.Launch 兼容的实时身份校验接口。"""

    def __init__(
        self,
        driver: QmtProxyDriver,
        session: DriverSession,
        *,
        root: Path | None = None,
        enabled: bool = False,
        inventory=None,
        opening_baseline=None,
        live_rules=None,
    ):
        self._driver = driver
        self._session = session
        self.root = root
        self.expected = session.expected
        self.generation = session.process_generation
        self.enabled = bool(enabled)
        self.inventory = inventory
        self.opening_baseline = opening_baseline
        self.live_rules = live_rules
        self.changed = session.changed

    def check(self, sdk=None, *, timeout=None) -> str:
        self._driver.check_runtime_alive(self._session, timeout=timeout)
        return self._session.process_generation

    def invalidate(self, message: str) -> None:
        if self._session.changed is not None:
            self._session.changed.set()
        raise ValueError(message)


class HostHeartbeat:
    """无死锁在线运行心跳、成交归属发布与两阶段排空停机控制器。"""

    def __init__(
        self,
        *,
        run_id: str,
        runs_root: Path,
        state_db: Path,
        identity_digest: str,
        execution_mode: str,
        launch_source: str,
        interval: float = 5.0,
    ):
        self.run_id = run_id
        self.runs_root = Path(runs_root).resolve()
        self.run_dir = self.runs_root / run_id
        self.target = self.run_dir / 'status.json'
        self.state_db = Path(state_db)
        self.identity_digest = identity_digest
        self.interval = interval

        self.stop = Event()
        self.stop_operation_id: str | None = None
        self.channel_failed = False
        self.fatal_error: BaseException | None = None
        self.native_started = False
        self.drained = False
        self.daily_stop = False

        self._gate_cond = Condition(Lock())
        self._in_flight = 0
        self._report_lock = Lock()
        self._cursor = 0
        self._driver: QmtProxyDriver | None = None
        self._session: DriverSession | None = None

        proc = current_process_record(run_id)
        self.report = dict(
            **proc,
            sequence=0,
            launch_source=launch_source,
            runtime_state='starting',
            initialization='pending',
            market='waiting',
            decision='waiting',
            trade_channel='unverified',
            attribution_sequence=0,
            execution_mode=execution_mode,
        )
        self._hb_thread = Thread(target=self._heartbeat_loop, name='host-heartbeat', daemon=True)
        self._attr_thread = Thread(target=self._attribution_loop, name='host-attribution', daemon=True)

    # 兼容旧Online类按需引用的非阻塞callback_lock语义
    class _CompatCallbackLock:
        def __init__(self, hb: 'HostHeartbeat'):
            self._hb = hb

        def acquire(self, blocking: bool = True) -> bool:
            return self._hb.enter_callback()

        def release(self) -> None:
            self._hb.leave_callback()

    @property
    def callback_lock(self):
        return self._CompatCallbackLock(self)

    def bind_driver_session(self, driver: QmtProxyDriver, session: DriverSession) -> None:
        self._driver = driver
        self._session = session

    def enter_callback(self) -> bool:
        with self._gate_cond:
            if self.stop.is_set():
                return False
            self._in_flight += 1
            return True

    def leave_callback(self) -> None:
        with self._gate_cond:
            self._in_flight = max(0, self._in_flight - 1)
            if self._in_flight == 0:
                self._gate_cond.notify_all()

    def wait_callbacks_idle(self, timeout: float = 10.0) -> bool:
        deadline = monotonic() + timeout
        with self._gate_cond:
            while self._in_flight > 0:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._gate_cond.wait(remaining)
            return True

    def update(self, **fields) -> None:
        with self._report_lock:
            self.report.update(fields)

    def market(self) -> None:
        self.update(market='received', last_market_at=utc_now_iso())

    def decision(self, state: str = 'evaluated') -> None:
        self.update(decision=state, last_decision_at=utc_now_iso())

    def check_stop_request(self) -> bool:
        req_path = self.run_dir / 'stop-request.json'
        if not req_path.exists():
            return self.stop.is_set()
        try:
            req = read_json(req_path)
        except (OSError, ValueError):
            return self.stop.is_set()
        if (
            isinstance(req, dict)
            and req.get('run_id') == self.run_id
            and isinstance(req.get('operation_id'), str)
            and req['operation_id']
        ):
            self.stop_operation_id = req['operation_id']
            self.stop.set()
        return self.stop.is_set()

    def poll_channel_health(self) -> bool:
        if self._driver is None or self._session is None:
            return False
        channel = self._session.paper_channel or self._session.trader_channel
        if channel is None:
            return False
        day = channel.state()
        if day < 0 and not self.stop.is_set():
            self.channel_failed = True
            self.stop.set()
            return False
        return day > 0

    def allow_write(self) -> bool:
        self.check_stop_request()
        if self.stop.is_set() or self._driver is None or self._session is None:
            return False
        if not self.poll_channel_health():
            return False
        ok = self._driver.allow_write(
            self._session,
            stop_requested=self.stop.is_set(),
        )
        if not ok:
            self.update(trade_channel='unverified', trade_channel_reason=None)
            return False
        self.check_stop_request()
        return not self.stop.is_set() and self.poll_channel_health()

    def write_status(self, *, fsync: bool = False) -> None:
        with self._report_lock:
            self.report['sequence'] += 1
            self.report['heartbeat_at'] = utc_now_iso()
            snapshot = dict(self.report)
        atomic_write_json(self.target, snapshot, fsync=fsync or self.stop.is_set())

    def publish_attribution(self) -> None:
        if not self.state_db.is_file() or not self.identity_digest:
            return
        from attribution import changed_days, publish

        try:
            days = changed_days(self.state_db, self._cursor)
        except Exception:
            return
        failed: set[str] = set()
        published_any = False
        max_cursor = self._cursor
        for day, cur in days:
            try:
                count = publish(self.state_db, self.runs_root, self.identity_digest, day, failed_runs=failed)
            except Exception:
                failed.add(str(day))
                continue
            if count > 0:
                published_any = True
            if not failed:
                max_cursor = max(max_cursor, cur)
        if not failed:
            self._cursor = max_cursor
        if published_any:
            with self._report_lock:
                self.report['attribution_sequence'] = int(self.report.get('attribution_sequence', 0)) + 1

    def _heartbeat_loop(self) -> None:
        while not self.stop.wait(self.interval):
            self.check_stop_request()
            if self._driver is not None and self._session is not None:
                try:
                    self._driver.check_runtime_alive(self._session, timeout=1.0)
                    self.poll_channel_health()
                    state, reason = self._driver.channel_state(
                        self._session,
                    )
                except Exception:
                    if self._session.changed is not None and self._session.changed.is_set():
                        state, reason = 'identity_changed', None
                        self.stop.set()
                    else:
                        state, reason = 'unverified', None
                self.update(trade_channel=state, trade_channel_reason=reason)
            if self.stop.is_set():
                return
            try:
                self.write_status()
            except OSError:
                pass

    def _attribution_loop(self) -> None:
        while not self.stop.wait(self.interval):
            self.publish_attribution()

    def start_background(self) -> None:
        self.write_status()
        self._hb_thread.start()
        self._attr_thread.start()

    def fail_fast(self, exc: BaseException, phase: str = 'callback') -> None:
        """在线回调异常快败：记录首个致命错误、刷盘 failed 状态并唤醒主循环排空停机。"""
        with self._report_lock:
            if getattr(self, 'fatal_error', None) is None:
                self.fatal_error = exc
                self.report.update(
                    runtime_state='failed',
                    error_code='callback_failed',
                    message=f'{phase}: {type(exc).__name__}: {exc}',
                )
        try:
            self.write_status(fsync=True)
        except OSError:
            pass
        self.stop.set()

    def shutdown_and_drain(self, exc_type=None, exc_val=None) -> bool:
        self.stop.set()
        idle = self.wait_callbacks_idle(timeout=10.0)
        if not self.native_started or self._driver is None or self._session is None:
            self.drained = True
        else:
            try:
                self.drained = idle and self._driver.close_local_channel(self._session)
            except Exception:
                self.drained = False
        if self._hb_thread.is_alive():
            self._hb_thread.join(timeout=3.0)
        if self._attr_thread.is_alive():
            self._attr_thread.join(timeout=3.0)
        try:
            self.publish_attribution()
        except Exception:
            pass
        changed = bool(self._session and self._session.changed and self._session.changed.is_set())
        fatal = getattr(self, 'fatal_error', None)
        is_interrupt = exc_type is not None and issubclass(exc_type, KeyboardInterrupt)
        failed = (bool(exc_type) and not is_interrupt) or fatal is not None or not self.drained or changed or self.channel_failed
        updates = dict(
            runtime_state='failed' if failed else 'stopping',
            trade_channel='identity_changed' if changed else 'lost',
            trade_channel_reason=None,
        )
        if failed and not self.report.get('message'):
            if exc_val is not None:
                updates['error_code'] = 'account_busy' if isinstance(exc_val, AccountBusyError) else 'startup_failed'
                updates['message'] = str(exc_val)
            elif fatal is not None:
                updates['error_code'] = 'callback_failed'
                updates['message'] = f'{type(fatal).__name__}: {fatal}'
            elif changed:
                updates['error_code'] = 'identity_changed'
                updates['message'] = '交易身份或 Proxy 进程代次已变化，策略已停机'
            elif self.channel_failed:
                updates['error_code'] = 'channel_failed'
                updates['message'] = '交易通道异常断开，策略已停机'
            elif not self.drained:
                updates['error_code'] = 'drain_failed'
                updates['message'] = '停机排空未能确认完成'
        self.update(**updates)
        self.write_status(fsync=True)
        return not failed

    def finalize_exit(self, exc_type, exc_val, exc_tb, *, exit_process: bool = True) -> None:
        from online_runtime import exit_host

        is_interrupt = exc_type is not None and issubclass(exc_type, KeyboardInterrupt)
        failed = (
            (exc_type is not None and not is_interrupt)
            or getattr(self, 'fatal_error', None) is not None
            or self.report.get('runtime_state') == 'failed'
        )
        try:
            if exc_type is not None and not is_interrupt:
                traceback.print_exception(exc_type, exc_val, exc_tb)
                if not self.report.get('message'):
                    self.update(
                        runtime_state='failed',
                        error_code='account_busy' if isinstance(exc_val, AccountBusyError) else 'startup_failed',
                        message=str(exc_val),
                    )
                    self.write_status(fsync=True)
            if self.stop_operation_id and not failed:
                self.update(runtime_state='stopping', stop_ready=True, stop_operation_id=self.stop_operation_id)
                self.write_status(fsync=True)
                if self.native_started and exit_process:
                    sleep(2.0)
            elif not failed:
                # Publish the fallback receipt only after the channel and account locks are closed.
                self.update(runtime_state='stopping', daily_stop=self.daily_stop and self.drained)
                self.write_status(fsync=True)
        finally:
            if self.native_started and exit_process:
                exit_host(int(failed))


def write_startup_failure_status(
    *,
    state_root: Path,
    run_id: str,
    launch_source: str,
    error_code: str,
    message: str,
) -> None:
    run_dir = Path(state_root).resolve() / 'runs' / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    proc = current_process_record(run_id)
    marker = run_dir / 'process.json'
    if marker.exists():
        # 严格遵守 run_id 所有权：若 process.json 已归属其他进程，严禁覆写原运行的 status.json
        try:
            existing = read_json(marker)
        except (OSError, ValueError):
            return
        if existing != proc:
            return
    else:
        try:
            with marker.open('x', encoding='utf-8') as stream:
                json.dump(proc, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            try:
                if read_json(marker) != proc:
                    return
            except (OSError, ValueError):
                return
        except OSError:
            pass
    payload = dict(
        **proc,
        sequence=1,
        heartbeat_at=utc_now_iso(),
        launch_source=launch_source,
        runtime_state='failed',
        initialization='failed',
        market='waiting',
        decision='waiting',
        trade_channel='unverified',
        execution_mode='unverified',
        error_code=error_code,
        message=message,
    )
    atomic_write_json(run_dir / 'status.json', payload, fsync=True)


def extract_allocation_seeds(
    manifest: StrategyManifest,
    resolved_settings: dict,
    scope_prefix: str,
) -> list[list[str]] | None:
    members = [resolved_settings, *resolved_settings.get('members', [])]
    # 分账策略必须提供本金，普通策略也可以用正数 initial_cash 或 allocation_cash 启用分账。
    policies = manifest.member_manifests

    def _member_amount(row: dict) -> float | int | None:
        p = row.get('parameters') or {}
        for key in ('allocation_cash', 'initial_cash'):
            val = p.get(key)
            if val is not None and float(val) > 0:
                return val
        if policies[row.get('strategy', manifest.id)].position_policy in ('paper_allocation', 'allocation'):
            val = p.get('capital')
            if val is not None and float(val) > 0:
                return val
        return None

    amounts = [_member_amount(m) for m in members]
    if not any(a is not None for a in amounts):
        if any(m.position_policy in ('paper_allocation', 'allocation') for m in policies.values()):
            raise ValueError('分账策略须为每位成员指定大于 0 的分账初始资金')
        return None
    if any(a is None for a in amounts):
        raise ValueError('启用分账时，组内每位成员均须填写大于 0 的初始资金')
    seeds = []
    for row, amt in zip(members, amounts):
        inst_name = row.get('instance_name') or manifest.id
        seeds.append([f'{scope_prefix}/{inst_name}', str(amt)])
    return seeds


class OnlineRunner:
    """统一在线策略与多成员策略组运行器（CLI 与观衡同源入口）。"""

    def __init__(
        self,
        repo_root: Path | None = None,
        *,
        strategy_root: Path | None = None,
        driver: QmtProxyDriver | None = None,
        engine_factory=None,
        trader_channel_factory=None,
        exit_process: bool = True,
    ):
        self.repo_root = Path(repo_root or Path(__file__).resolve().parents[2]).resolve()
        _ensure_strategies_on_path(self.repo_root)
        self.strategy_root = Path(strategy_root or (self.repo_root / 'strategies')).resolve()
        self.driver = driver or QmtProxyDriver(self.repo_root)
        self._engine_factory = engine_factory
        self._trader_channel_factory = trader_channel_factory
        self._exit_process = exit_process

    def _default_state_root(self, deployment_path: Path | None, cfg: dict | None, override: Path | None) -> Path:
        if override is not None:
            return Path(override).expanduser().resolve()
        if cfg and cfg.get('state_root') and deployment_path is not None:
            raw = Path(cfg['state_root'])
            return raw.resolve() if raw.is_absolute() else (deployment_path.parent / raw).resolve()
        return (self.repo_root / 'build/guanheng-manager').resolve()

    @staticmethod
    def _claim_run_process_marker(runs_root: Path, run_id: str) -> dict:
        run_dir = runs_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        record = current_process_record(run_id)
        marker = run_dir / 'process.json'
        try:
            with marker.open('x', encoding='utf-8') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if read_json(marker) != record:
                raise ValueError(f'运行编号 {run_id} 已被其他进程使用')
        return record

    def run(
        self,
        *,
        strategy_id: str | None = None,
        group_id: str | None = None,
        params=None,
        launch_target: dict | None = None,
        deployment_path: str | Path | None = None,
        state_root: str | Path | None = None,
        run_id: str | None = None,
        launch_source: str = 'cli',
        max_run_seconds: float | None = None,
    ) -> dict:
        if bool(strategy_id) == bool(group_id):
            raise ValueError('在线启动须指定 <strategy_id> 或 --group <group_id> 二者之一（不可同时指定）')
        actual_run_id = run_id or uuid4().hex
        if not re.fullmatch(r'[0-9a-f]{32}', actual_run_id):
            raise ValueError('run_id 须为 32 位小写十六进制 UUID')

        fallback_state_root = self._default_state_root(
            None, None, Path(state_root) if state_root is not None else None
        )
        out_state_root_box = [fallback_state_root]
        hb_finalized_box = [False]

        try:
            return self._execute_online(
                strategy_id=strategy_id,
                group_id=group_id,
                params=params,
                explicit_launch_target=launch_target,
                explicit_deployment=deployment_path,
                state_root_override=Path(state_root) if state_root is not None else None,
                run_id=actual_run_id,
                launch_source=launch_source,
                max_run_seconds=max_run_seconds,
                out_state_root_box=out_state_root_box,
                hb_finalized_box=hb_finalized_box,
            )
        except AccountBusyError as exc:
            if not hb_finalized_box[0]:
                write_startup_failure_status(
                    state_root=out_state_root_box[0],
                    run_id=actual_run_id,
                    launch_source=launch_source,
                    error_code='account_busy',
                    message=str(exc),
                )
            raise
        except Exception as exc:
            if not hb_finalized_box[0]:
                code = 'instance_busy' if '实例已在运行' in str(exc) else 'startup_failed'
                write_startup_failure_status(
                    state_root=out_state_root_box[0],
                    run_id=actual_run_id,
                    launch_source=launch_source,
                    error_code=code,
                    message=str(exc),
                )
            raise

    def _execute_online(
        self,
        *,
        strategy_id: str | None,
        group_id: str | None,
        params,
        explicit_launch_target: dict | None,
        explicit_deployment: str | Path | None,
        state_root_override: Path | None,
        run_id: str,
        launch_source: str,
        max_run_seconds: float | None,
        out_state_root_box: list[Path],
        hb_finalized_box: list[bool],
    ) -> dict:
        parsed_overrides = load_params_argument(params) if isinstance(params, (str, Path)) else params
        launch_target = (
            explicit_launch_target
            if isinstance(explicit_launch_target, dict)
            else (
                parsed_overrides.get('launch_target')
                if isinstance(parsed_overrides, dict) and isinstance(parsed_overrides.get('launch_target'), dict)
                else None
            )
        )

        group_spec = None
        if group_id is not None:
            # 若未显式传 --state-root，先尝试从部署配置（explicit_deployment 或公共 strategies/online.local.json）探测自定义 state_root
            lookup_state_root = out_state_root_box[0]
            if state_root_override is None:
                probe_dep = (
                    Path(explicit_deployment).expanduser().resolve()
                    if explicit_deployment is not None
                    else (self.strategy_root / 'online.local.json')
                )
                if probe_dep.is_file():
                    try:
                        probe_cfg = load_deployment_config(probe_dep)
                        lookup_state_root = self._default_state_root(probe_dep, probe_cfg, None)
                        out_state_root_box[0] = lookup_state_root
                    except (OSError, ValueError):
                        pass
            manifest, group_spec, resolved_settings = resolve_saved_group(
                lookup_state_root, self.strategy_root, group_id
            )
            if parsed_overrides:
                raise ValueError('使用 --group 启动已保存策略组时，请直接在组定义中维护参数，不支持同时叠加 --params')
        else:
            discovered = discover_strategies(self.strategy_root)
            if strategy_id not in discovered:
                raise LookupError(f'未找到已登记的策略: {strategy_id}')
            manifest = StrategyManifest(discovered[strategy_id], strategy_id, 'online')
            resolved_settings = manifest.resolve_settings(parsed_overrides, strategy_root=self.strategy_root)

        dep_path = resolve_deployment_path(
            strategy_folder=manifest.folder,
            strategy_root=self.strategy_root,
            explicit_deployment=explicit_deployment,
        )
        dep_cfg, actual_dep_digest = load_deployment_config_with_digest(dep_path)
        if launch_target is not None:
            expected_dep_digest = launch_target.get('deployment_digest')
            if isinstance(expected_dep_digest, str) and expected_dep_digest:
                if actual_dep_digest != expected_dep_digest:
                    raise ValueError('部署配置 online.local.json 已在启动确认后发生变化，已阻断启动')
        effective_state_root = self._default_state_root(dep_path, dep_cfg, state_root_override)
        out_state_root_box[0] = effective_state_root

        # 若 --group 之前按默认目录读取，而部署文件另行指定了不同的 state_root，则以实际 state_root 重新解析核对
        if group_id is not None and effective_state_root != self._default_state_root(None, None, state_root_override):
            manifest, group_spec, resolved_settings = resolve_saved_group(
                effective_state_root, self.strategy_root, group_id
            )

        driver_name = dep_cfg.get('driver', 'qmt_proxy')
        if driver_name != self.driver.name:
            raise ValueError(f'当前宿主未安装驱动 {driver_name}（可用驱动: {self.driver.name}）')
        members = [resolved_settings, *resolved_settings.get('members', [])]
        manifests = manifest.member_manifests
        writable = bool(dep_cfg.get('enable_execution', False))
        for spec in manifests.values():
            missing_caps = set(spec.required_capabilities) - set(self.driver.capabilities)
            if missing_caps:
                raise ValueError(f'策略 {spec.id} 要求的通道能力 {sorted(missing_caps)} 当前驱动 {driver_name} 暂不支持')
            if spec.read_only and writable:
                raise ValueError('此示例只用于观察，请关闭在线交易执行')
            if spec.position_policy == 'diff' and writable:
                raise ValueError('首版暂不开放 position_policy="diff" 的共享账户可写执行')
            if spec.position_policy == 'paper_allocation' and dep_cfg.get('trade_route') != 'local_paper':
                raise ValueError('仿真专用策略不能使用实盘，分账策略须显式选择 allocation')
        if launch_target is not None and writable:
            require_live_automation_target(launch_target, dep_cfg.get('trade_route'))

        group_uid = resolved_settings.get('portfolio_uid')
        effective_group_id = group_id or resolved_settings.get('portfolio_id') or resolved_settings.get('group_id')
        scope_prefix = group_uid or effective_group_id or manifest.id
        from runtime_paths import ledger_digest
        allocation_seeds = extract_allocation_seeds(manifest, resolved_settings, scope_prefix)

        if writable and len(manifests) > 1 and not allocation_seeds:
            raise ValueError('异构策略共享可写账户须为全部成员配置分账')
        if resolved_settings.get('inventory'):
            inventory = resolved_settings['inventory']
            inventory['instruments'] = group_instruments(resolved_settings)
            for (member_id, _), member in zip(allocation_seeds or [], members):
                allowed = {wt_code_to_qmt_symbol(code) for code in member['instruments']}
                if not inventory.get('quantities', {}).get(member_id, {}).keys() <= allowed:
                    raise ValueError(f'接管证券超出成员 {member_id} 的交易范围')
        runs_root = effective_state_root / 'runs'
        proc_record = self._claim_run_process_marker(runs_root, run_id)

        # 实例级作用域锁（防止同一单策略或同一策略组从 CLI 与 WatchDog 双开）
        instance_scope_dir = effective_state_root / 'strategy-runtime'
        if group_uid:
            instance_scope_dir = instance_scope_dir / 'groups' / group_uid / manifest.id
        else:
            instance_scope_dir = instance_scope_dir / manifest.id
        instance_scope_dir.mkdir(parents=True, exist_ok=True)

        self.driver.check_native(dep_path, dep_cfg)

        previous_cwd = Path.cwd()
        hb_box: list[HostHeartbeat | None] = [None]

        def _outer_finalize(exc_t, exc_v, exc_tb):
            hb = hb_box[0]
            if hb is not None:
                hb_finalized_box[0] = True
                hb.finalize_exit(exc_t, exc_v, exc_tb, exit_process=self._exit_process)
            return False

        with ExitStack() as stack:
            # 必须注册在 ExitStack 最外层（早于 owner.sqlite 与 AccountWriteLock）：
            # 确保停机时所有 SQLite 锁、账户排他锁与 SDK 均先彻底关闭释放，最后才写出 stop_ready: true 并退出进程。
            stack.push(_outer_finalize)
            stack.callback(lambda: os.chdir(previous_cwd))
            owner_conn = stack.enter_context(
                closing(sqlite3.connect(instance_scope_dir / 'owner.sqlite', timeout=0, isolation_level=None))
            )
            try:
                owner_conn.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError:
                cur_ptr = read_json(instance_scope_dir / 'current-run.json') or {}
                raise RuntimeError(
                    f"该策略实例已在运行中 (run_id={cur_ptr.get('run_id', '未知')}, pid={cur_ptr.get('pid', '未知')})"
                ) from None

            if sys.platform == 'win32' and self._engine_factory is None:
                import ctypes
                import ssl  # 先加载 CPython 配套的 OpenSSL，再加入交易 SDK 的 DLL 搜索目录。

                sdk_lib = self.driver.locate(dep_path, dep_cfg, 'sdk_library')
                stack.enter_context(os.add_dll_directory(str(sdk_lib.parent)))
                if dep_cfg.get('dependency_dir'):
                    stack.enter_context(
                        os.add_dll_directory(str(self.driver.locate(dep_path, dep_cfg, 'dependency_dir')))
                    )
                ctypes.CDLL(str(sdk_lib))

            # 六步交接步骤 ① & ②：校验身份与确认目标（先于拿锁与核销），获取用户级账户排他锁并核销上一轮/本轮未决记录
            session = self.driver.verify_and_lock(
                deployment_path=dep_path,
                deployment=dep_cfg,
                run_id=run_id,
                strategy_id=manifest.id,
                group_id=effective_group_id,
                group_uid=group_uid,
                strategy_folder=manifest.folder,
                writable=writable,
                allocation_seeds=allocation_seeds,
                state_root_override=effective_state_root,
                stack=stack,
                launch_target=launch_target,
            )

            private_dir = session.runtime_dir
            private_dir.mkdir(parents=True, exist_ok=True)
            generated_dir = private_dir / 'generated'
            generated_dir.mkdir(parents=True, exist_ok=True)
            id_marker = generated_dir / 'qmt-identity'
            if not id_marker.exists():
                with id_marker.open('x', encoding='ascii') as stream:
                    stream.write(session.recovery_id)

            exec_mode = session.expected['active_trade_route'] if writable else 'read_only'
            if launch_target is not None:
                pinned_mode = launch_target.get('execution_mode')
                if pinned_mode and pinned_mode != 'unverified' and exec_mode != pinned_mode:
                    raise ValueError(f'实际执行方式 {exec_mode} 与启动确认目标 {pinned_mode} 不符，已阻断启动')
                require_live_automation_target(launch_target, exec_mode)
                pinned_expected = launch_target.get('expected')
                if isinstance(pinned_expected, dict) and session.expected != pinned_expected:
                    raise ValueError('实际交易账户或路由代次与启动确认目标不符，已阻断启动')
                pinned_rec = launch_target.get('recovery_id')
                if isinstance(pinned_expected, dict) and pinned_rec and session.recovery_id != pinned_rec:
                    raise ValueError('实际恢复目录身份与启动确认目标不符，已阻断启动')
            cta = manifest.engine == 'cta'

            heartbeat = HostHeartbeat(
                run_id=run_id,
                runs_root=runs_root,
                state_db=private_dir / 'commands.sqlite',
                identity_digest=session.identity_digest,
                execution_mode=exec_mode,
                launch_source=launch_source,
            )
            heartbeat.bind_driver_session(self.driver, session)
            hb_box[0] = heartbeat

            # 持久化宿主自建 run.json 与 current-run.json（供归属导出与观衡状态发现共用）
            member_names = [m.get('instance_name') or manifest.id for m in members]
            run_descriptor = dict(
                version=2,
                run_id=run_id,
                launch_source=launch_source,
                group_id=effective_group_id,
                portfolio_uid=group_uid,
                strategy_id=manifest.id,
                strategy_version=manifest.version,
                execution_mode=exec_mode,
                enable_execution=writable,
                driver=self.driver.name,
                expected=session.expected,
                identity_digest=session.identity_digest,
                recovery_id=session.recovery_id,
                runtime_dir=str(private_dir),
                parameters_digest=canonical_digest(resolved_settings),
                settings=resolved_settings,
                allocation=allocation_seeds,
                allocation_account=ledger_digest(session.expected) if allocation_seeds else None,
                started_at=utc_now_iso(),
            )
            atomic_write_json(runs_root / run_id / 'run.json', run_descriptor)
            current_ptr = dict(
                **proc_record,
                group_id=effective_group_id,
                portfolio_uid=group_uid,
                strategy_id=manifest.id,
                strategy_version=manifest.version,
                launch_source=launch_source,
                execution_mode=exec_mode,
                runtime_dir=str(private_dir),
                parameters_digest=run_descriptor['parameters_digest'],
                settings=resolved_settings,
                started_at=run_descriptor['started_at'],
            )
            atomic_write_json(instance_scope_dir / 'current-run.json', current_ptr)

            # 加载市场与品种资料
            shared_stub = dict(
                storage_root=str(session.storage_root),
                collection_enabled=session.collection_enabled,
                calendar_file=str(session.calendar_file),
                **({'session_file': str(session.session_file)} if session.session_file else {}),
            )
            from market_data import ReaderSession, market_config, online_bars

            # 各策略独立校验行情需求，单进程共用原价历史，按需附加复权因子。
            markets = {
                key: market_config(dict(id=key, engine=spec.engine, online=dict(market_data=spec.market_data)),
                                   'online', dep_cfg, shared_stub, shared_calendar=True)
                for key, spec in manifests.items()
            }
            market = markets[manifest.id]
            reader_session = ReaderSession(
                market['storage_root'], run_id, managed=session.collection_enabled, cli=launch_source == 'cli',
            )
            commodities_path, contracts_path = self._resolve_basefiles(dep_path, dep_cfg)
            comm_rules, spot_lots = load_commodity_rules(commodities_path)
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 100
            if self.driver.name == 'qmt_proxy' and contracts_path.is_file():
                catalogue = read_json(contracts_path) or {}
                for member_item in members:
                    for code in member_item['instruments']:
                        parts = code.split('.')
                        if (
                            len(parts) != 3
                            or parts[0] not in ('SSE', 'SZSE')
                            or parts[1] not in ('STK', 'ETF')
                            or catalogue.get(parts[0], {}).get(parts[2], {}).get('product') != parts[1]
                        ):
                            raise ValueError(f'{code} 不在本机股票或 ETF 合约资料内')

            # 六步交接步骤 ③ & ④：全账户零在挂委托与持仓对账 / 分账建账核验
            paper_channel = None
            if writable:
                if allocation_seeds:
                    from paper_allocation import PaperChannel
                    from runtime_paths import allocation_file, has_allocation

                    inv = resolved_settings.get('inventory')
                    launch_shim = _SessionLaunchShim(
                        self.driver,
                        session,
                        root=runs_root,
                        enabled=writable,
                        inventory=inv,
                        live_rules=dep_cfg.get('live_allocation_rules'),
                        opening_baseline=(inv or {}).get('baseline') if isinstance(inv, dict) else None,
                    )
                    ledger_db = allocation_file(effective_state_root, session.expected).resolve()
                    try:
                        paper_channel = stack.enter_context(
                            closing(PaperChannel(launch_shim, session.sdk, dict(allocation_seeds)))
                        )
                    finally:
                        # 即使 PaperChannel.__init__ 在建账提交后的末尾 poll() 瞬时失败，也必须立即绑定已创建的分账库路径
                        if has_allocation(effective_state_root, session.expected):
                            session.account_lock.bind_allocation_ledger(ledger_db)
                    session.paper_channel = paper_channel
                    # 六步交接步骤 ⑤（分账分支）：核账建账全部成功后原子更新 last-writer.json
                    session.account_lock.commit_last_writer(
                        writer_mode='allocation',
                        db_path=ledger_db,
                        client_id=session.client_id,
                        expected=session.expected,
                    )
                else:
                    baseline = self.driver.query_positions(session)
                    self.driver.verify_strict_baseline(
                        baseline=baseline,
                        generated_dir=generated_dir,
                        member_names=member_names,
                        engine=manifest.engine,
                    )

            if manifest.runtime == 'wtgo':
                return self._run_wtgo_online(
                    manifest=manifest,
                    manifests=manifests,
                    members=members,
                    member_names=member_names,
                    dep_path=dep_path,
                    dep_cfg=dep_cfg,
                    session=session,
                    market=market,
                    commodities_path=commodities_path,
                    contracts_path=contracts_path,
                    private_dir=private_dir,
                    generated_dir=generated_dir,
                    lot=lot,
                    writable=writable,
                    paper_channel=paper_channel,
                    allocation_seeds=allocation_seeds,
                    heartbeat=heartbeat,
                    reader_session=reader_session,
                    run_id=run_id,
                    run_descriptor=run_descriptor,
                    stack=stack,
                    max_run_seconds=max_run_seconds,
                )

            wt_config, engine = self._assemble_wt_engine(
                manifest=manifest,
                session=session,
                market=market,
                commodities_path=commodities_path,
                contracts_path=contracts_path,
                private_dir=private_dir,
                generated_dir=generated_dir,
                lot=lot,
                writable=writable,
                use_paper_channel=paper_channel is not None,
            )

            adapters = self._mount_strategies(
                engine=engine,
                manifests=manifests,
                members=members,
                session=session,
                markets=markets,
                comm_rules=comm_rules,
                lot=lot,
                writable=writable,
                heartbeat=heartbeat,
                allocation_seeds=allocation_seeds,
                paper_channel=paper_channel,
                online_bars_fn=online_bars,
            )
            for adapter in adapters:
                if hasattr(adapter, 'close_indicators'):
                    stack.callback(adapter.close_indicators)

            # 停机先排空回调和通道，再释放分账库及账户排他锁。
            heartbeat.start_background()
            stack.push(lambda exc_t, exc_v, _tb: (heartbeat.shutdown_and_drain(exc_t, exc_v), False)[1])

            # 提交 WT 配置并绑定交易通道
            heartbeat.check_stop_request()
            if not heartbeat.stop.is_set():
                self.driver.check_runtime_alive(session)
                if paper_channel is None:
                    session.trader_channel = self._open_trader_channel(dep_path, dep_cfg, private_dir, run_id)
                if reader_session.closing(starting=True):
                    raise ValueError("盘中缓存即将清理，取消本次启动")
                heartbeat.native_started = True
                engine.commitConfig()
                if manifest.engine == 'hft':
                    for adapter in adapters:
                        engine.add_hft_strategy(adapter, trader='qmt')
                if paper_channel is None and session.trader_channel.state() < 0:
                    raise RuntimeError('未加载本次运行的交易插件')

                if writable and paper_channel is None:
                    # 六步交接步骤 ③ 复核 + ④ & ⑤：插件已打开 commands.sqlite，再次确认零挂单与基线后提交 last-writer.json
                    baseline = self.driver.query_positions(session)
                    self.driver.verify_strict_baseline(
                        baseline=baseline,
                        generated_dir=generated_dir,
                        member_names=member_names,
                        engine=manifest.engine,
                    )
                    session.account_lock.commit_last_writer(
                        writer_mode='strict',
                        db_path=private_dir / 'commands.sqlite',
                        client_id=session.client_id,
                        expected=session.expected,
                    )

                heartbeat.check_stop_request()
                if not heartbeat.stop.is_set():
                    if current_thread() is main_thread() and hasattr(signal, 'SIGTERM'):
                        prev_sigterm = signal.getsignal(signal.SIGTERM)

                        def _on_sigterm(_signum, _frame):
                            heartbeat.stop.set()

                        signal.signal(signal.SIGTERM, _on_sigterm)
                        stack.callback(signal.signal, signal.SIGTERM, prev_sigterm)

                    # 六步交接步骤 ⑥：开放运行与交易写入
                    if reader_session.closing(starting=True):
                        raise ValueError("盘中缓存即将清理，取消本次启动")
                    engine.run(True)
                    heartbeat.update(runtime_state='running')
                    heartbeat.write_status()
                    deadline = monotonic() + max_run_seconds if max_run_seconds is not None else None
                    try:
                        while not heartbeat.stop.wait(0.1):
                            heartbeat.check_stop_request()
                            if session.changed is not None and session.changed.is_set():
                                heartbeat.stop.set()
                            heartbeat.poll_channel_health()
                            if not heartbeat.stop.is_set() and reader_session.closing():
                                heartbeat.daily_stop = True
                                heartbeat.stop.set()
                            if cta and not heartbeat.stop.is_set():
                                for adapter in adapters:
                                    adapter.on_idle()
                            if deadline is not None and monotonic() >= deadline:
                                heartbeat.stop.set()
                    except KeyboardInterrupt:
                        heartbeat.stop.set()

            return dict(
                run_id=run_id,
                runtime_dir=str(private_dir),
                recovery_id=session.recovery_id,
                wt_config=wt_config,
                run_descriptor=run_descriptor,
            )

    def _resolve_basefiles(self, dep_path: Path, dep_cfg: dict) -> tuple[Path, Path]:
        common_dir = self.strategy_root / 'wtpy_demos/common'
        if not common_dir.is_dir():
            common_dir = self.repo_root / 'strategies/wtpy_demos/common'
        default_comm = common_dir / 'qmt_commodities.json'
        default_cont = common_dir / 'qmt_contracts.json'
        comm = (
            self.driver.locate(dep_path, dep_cfg, 'commodities')
            if dep_cfg.get('commodities')
            else default_comm.resolve(strict=True)
        )
        cont = (
            self.driver.locate(dep_path, dep_cfg, 'contracts')
            if dep_cfg.get('contracts')
            else default_cont.resolve(strict=True)
        )
        return comm, cont

    def _open_trader_channel(self, dep_path: Path, dep_cfg: dict, private_dir: Path, run_id: str):
        if self._trader_channel_factory is not None:
            return self._trader_channel_factory(private_dir, run_id)
        from online_runtime import TraderChannel

        trader_lib = self.driver.locate(dep_path, dep_cfg, 'trader_library')
        copied = private_dir / 'traders' / trader_lib.name
        return TraderChannel(copied if copied.is_file() else trader_lib, run_id)

    def _run_wtgo_online(
        self,
        *,
        manifest: StrategyManifest,
        manifests: dict[str, StrategyManifest],
        members: list[dict],
        member_names: list[str],
        dep_path: Path,
        dep_cfg: dict,
        session: DriverSession,
        market: dict,
        commodities_path: Path,
        contracts_path: Path,
        private_dir: Path,
        generated_dir: Path,
        lot: int,
        writable: bool,
        paper_channel,
        allocation_seeds,
        heartbeat: HostHeartbeat,
        reader_session,
        run_id: str,
        run_descriptor: dict,
        stack: ExitStack,
        max_run_seconds: float | None,
    ) -> dict:
        import subprocess
        import yaml
        from market_data import online_store
        from online_runtime import cta_filters
        from .wtgo_ipc import GoMemberAllocationStub, GoOnlineIPCServer, GoRemoteTraderChannel, write_wtgo_online_holidays
        from .wtgo_runtime import (
            porter_library_path,
            resolve_wt_runtime_dir,
            resolve_wtgo_binary,
            verify_wtgo_binary,
            wtgo_subprocess_env,
        )

        wtgo_bin = resolve_wtgo_binary(self.repo_root)
        runtime_dir = resolve_wt_runtime_dir(
            self.repo_root,
            deployment_path=dep_path,
            deployment_cfg=dep_cfg,
            kind='online',
            prefer_deployment=True,
        )
        if writable and paper_channel is None:
            verify_wtgo_binary(
                wtgo_bin,
                required_entrypoints=[
                    m.entrypoint
                    for m in manifests.values()
                    if getattr(m, 'runtime', 'python') == 'wtgo' and getattr(m, 'entrypoint', None)
                ],
                require_manifest=True,
            )
        porter_lib = porter_library_path(runtime_dir, 'online')
        extra_dirs: list[Path] = []
        if dep_cfg.get('dependency_dir'):
            try:
                extra_dirs.append(self.driver.locate(dep_path, dep_cfg, 'dependency_dir'))
            except (OSError, ValueError):
                pass
        if dep_cfg.get('sdk_library'):
            try:
                extra_dirs.append(self.driver.locate(dep_path, dep_cfg, 'sdk_library').parent)
            except (OSError, ValueError):
                pass

        copied_parser: Path | None = None
        copied_trader: Path | None = None
        for key, sub in (('parser_library', 'parsers'), ('trader_library', 'traders')):
            if dep_cfg.get(key):
                try:
                    lib = self.driver.locate(dep_path, dep_cfg, key)
                    (private_dir / sub).mkdir(exist_ok=True)
                    dst = (private_dir / sub / lib.name).resolve()
                    shutil.copy2(lib, dst)
                    if key == 'parser_library':
                        copied_parser = dst
                    else:
                        copied_trader = dst
                except (OSError, ValueError):
                    if key == 'parser_library' or (writable and paper_channel is None):
                        raise
        if writable and paper_channel is None and copied_trader is None and self._trader_channel_factory is None:
            raise ValueError('可写严格模式缺少 trader_library 配置')

        cta = manifest.engine == 'cta'
        demos_dir = self.strategy_root / 'wtpy_demos'
        if not demos_dir.is_dir():
            demos_dir = self.repo_root / 'strategies/wtpy_demos'
        assets_dir = demos_dir / ('cta' if cta else 'hft')
        common_dir = demos_dir / 'common'
        log_tpl = assets_dir / 'logcfg.yaml'
        if not log_tpl.is_file():
            log_tpl = common_dir / 'logcfg.yaml'
        log_cfg_path = private_dir / 'logcfg.yaml'
        if log_tpl.is_file():
            shutil.copy2(log_tpl, log_cfg_path)
        else:
            log_cfg_path.write_text('root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n', encoding='utf-8')

        if session.session_file is None:
            raise ValueError('在线运行缺少交易时段配置文件 cta_session_file')

        wt_config = yaml.safe_load((assets_dir / 'config.yaml').read_text(encoding='utf-8'))
        wt_config['basefiles'] = dict(
            commodity=str(commodities_path),
            contract=str(contracts_path),
            session=str(session.session_file),
        )
        wt_config['bspolicy'] = str((demos_dir / 'cta/actpolicy.yaml') if cta else (assets_dir / 'actpolicy.yaml'))
        wt_config['data']['store'] = online_store(market, wt_config['data']['store'])
        if 'align_by_section' in market:
            wt_config['data']['align_by_section'] = bool(market['align_by_section'])
        if cta:
            wt_config['env']['filters'] = cta_filters(private_dir)
            wt_config['env'].setdefault('fees', str(common_dir / 'fees_etf.json'))
            executors = yaml.safe_load((demos_dir / 'cta/executers.yaml').read_text(encoding='utf-8'))['executers']
            executors[0]['policy']['default']['lots'] = lot
            wt_config['executers'] = executors if (writable and paper_channel is None) else []

        if copied_parser is not None:
            wt_config['parsers'] = [
                dict(active=True, id='qmt', module='ParserQmtProxy', proxy=session.proxy_config)
            ]
        else:
            wt_config['parsers'] = []
        if paper_channel is not None or copied_trader is None:
            wt_config['traders'] = []
            wt_config['executers'] = []
        else:
            wt_config['traders'] = [{
                'active': True,
                'id': 'qmt',
                'module': 'TraderQmtProxy',
                **self.driver.trader_config_dict(session),
                'writes_enabled': bool(writable),
            }]
        if market.get('calendar'):
            hol_path = write_wtgo_online_holidays(market['calendar'], private_dir / 'wt-range-holidays.json')
            wt_config['basefiles']['holiday'] = str(hol_path)
            wt_config['data']['store']['module'] = 'WtDataStorage'

        wt_json_path = private_dir / 'wt.json'
        wt_json_path.write_text(json.dumps(wt_config), encoding='ascii')

        def _skip(reason: str) -> None:
            print('分账策略跳过', reason, flush=True)
            heartbeat.decision('skipped')

        member_specs = []
        coordinators_by_member: dict[str, AllocationBatchCoordinator] = {}
        batches: dict[tuple[str, str | None], list[str]] = {}
        for idx, member in enumerate(members):
            spec = manifests[member['strategy']]
            member_id = allocation_seeds[idx][0] if allocation_seeds else member.get('instance_name') or spec.id
            if paper_channel is not None:
                if len(member['instruments']) != 1:
                    raise ValueError('目标仓位合单成员须指定单个交易标的')
                batch_key = (member['instruments'][0], member['parameters'].get('period'))
                batches.setdefault(batch_key, []).append(member_id)
            member_specs.append(dict(
                instance_name=member_names[idx],
                member_id=member_id,
                strategy_id=spec.id,
                entrypoint=spec.entrypoint,
                engine=spec.engine,
                instruments=list(member['instruments']),
                lot=lot,
                slippage=int((member.get('slippage') or {}).get('value', 0)),
                ratio_slippage=(member.get('slippage') or {}).get('unit') == 'bps',
                observe_only=not writable,
                parameters=dict(member.get('parameters') or {}),
            ))

        batch_coordinators = {
            key: AllocationBatchCoordinator(
                channel=paper_channel,
                member_ids=ids,
                std_code=key[0],
                lot=lot,
                allow_write_fn=heartbeat.allow_write,
                on_skip_fn=_skip,
            )
            for key, ids in batches.items()
        }
        member_stubs: dict[str, GoMemberAllocationStub] = {}
        member_expected_codes = {
            spec['member_id']: spec['instruments'][0]
            for spec in member_specs
            if spec.get('instruments')
        }
        for key, coord in batch_coordinators.items():
            for m_id in batches[key]:
                coordinators_by_member[m_id] = coord
                stub = GoMemberAllocationStub(expected_code=member_expected_codes.get(m_id))
                coord.register_adapter(m_id, stub)
                member_stubs[m_id] = stub

        remote_tc: GoRemoteTraderChannel | None = None
        trader_check_lib = ''
        if paper_channel is None:
            if self._trader_channel_factory is not None:
                session.trader_channel = self._trader_channel_factory(private_dir, run_id)
                if copied_trader is not None:
                    trader_check_lib = str(copied_trader.resolve())
            elif copied_trader is not None:
                trader_check_lib = str(copied_trader.resolve())
                remote_tc = GoRemoteTraderChannel()
                session.trader_channel = remote_tc

        def _ensure_not_stopping() -> None:
            heartbeat.check_stop_request()
            if heartbeat.stop.is_set():
                raise RuntimeError('启动已取消')
            self.driver.check_runtime_alive(session)
            if reader_session.closing(starting=True):
                raise RuntimeError('启动已取消')

        def _on_before_run(trader_state: int) -> None:
            before_run_budget = 20.0
            started = monotonic()
            if remote_tc is not None:
                remote_tc.update_state(trader_state)
            if trader_state < 0:
                raise RuntimeError('未加载本次运行的交易插件')
            _ensure_not_stopping()
            if writable and paper_channel is None:
                baseline = self.driver.query_positions(session)
                self.driver.verify_strict_baseline(
                    baseline=baseline,
                    generated_dir=generated_dir,
                    member_names=member_names,
                    engine=manifest.engine,
                )
                _ensure_not_stopping()
                if monotonic() - started >= before_run_budget:
                    raise TimeoutError('启动前核账超时，已取消账户锁登记')
                if not ipc.has_active_client():
                    raise RuntimeError('wtgo 进程已断开，已取消账户锁登记')
                session.account_lock.commit_last_writer(
                    writer_mode='strict',
                    db_path=private_dir / 'commands.sqlite',
                    client_id=session.client_id,
                    expected=session.expected,
                )

        go_running_box = [False]

        def _on_go_event(evt: str, detail: str) -> None:
            if evt == 'init_ready':
                heartbeat.update(initialization='ready')
            elif evt == 'running':
                if heartbeat.fatal_error is None and not heartbeat.stop.is_set():
                    go_running_box[0] = True
                    heartbeat.update(runtime_state='running')
                    heartbeat.write_status()
            elif evt == 'market':
                heartbeat.market()
            elif evt == 'decision_submitted':
                heartbeat.decision('submitted')
            elif evt == 'decision_skipped':
                heartbeat.decision('skipped')
            elif evt == 'decision_blocked':
                heartbeat.decision('blocked')
            elif evt == 'trader_state' and remote_tc is not None:
                try:
                    remote_tc.update_state(int(detail))
                except ValueError:
                    pass
            elif evt == 'trader_drained' and remote_tc is not None:
                remote_tc.mark_drained(detail.strip().lower() == 'true')
            elif evt == 'error' and detail:
                phase = 'wtgo_startup' if not go_running_box[0] else 'wtgo'
                heartbeat.fail_fast(RuntimeError(detail), phase=phase)

        ipc = GoOnlineIPCServer(
            on_event=_on_go_event,
            allow_write=heartbeat.allow_write,
            coordinators=coordinators_by_member,
            on_before_run=_on_before_run,
            on_trader_state=(remote_tc.update_state if remote_tc is not None else None),
            on_evaluated=lambda: heartbeat.decision('evaluated'),
        )
        for m_id, stub in member_stubs.items():
            ipc.register_member_stub(m_id, stub, expected_code=member_expected_codes.get(m_id))
        stack.callback(ipc.close)

        wtgo_stop_path = private_dir / 'wtgo-stop.json'
        if wtgo_stop_path.exists():
            wtgo_stop_path.unlink(missing_ok=True)
        gh_spec = dict(
            runtime_dir=str(runtime_dir),
            library_path=str(porter_lib),
            private_dir=str(private_dir),
            generated_dir=str(generated_dir),
            wt_config_path=str(wt_json_path),
            log_config_path=str(log_cfg_path),
            commodity_file=str(commodities_path),
            stop_request_file=str(wtgo_stop_path),
            writable=bool(writable),
            use_allocation=paper_channel is not None,
            ipc_addr=ipc.addr,
            run_id=run_id,
            trader_check_lib=trader_check_lib,
            trader_id='qmt',
            members=member_specs,
        )
        spec_path = private_dir / 'gh-wtgo-online.json'
        atomic_write_json(spec_path, gh_spec)
        if os.name != 'nt':
            os.chmod(spec_path, 0o600)

        heartbeat.start_background()
        stack.push(lambda exc_t, exc_v, _tb: (heartbeat.shutdown_and_drain(exc_t, exc_v), False)[1])

        heartbeat.check_stop_request()
        if not heartbeat.stop.is_set():
            self.driver.check_runtime_alive(session)
            if paper_channel is None and session.trader_channel is not None and remote_tc is None and session.trader_channel.state() < 0:
                raise RuntimeError('未加载本次运行的交易插件')
            heartbeat.check_stop_request()
            if not heartbeat.stop.is_set():
                if current_thread() is main_thread() and hasattr(signal, 'SIGTERM'):
                    prev_sigterm = signal.getsignal(signal.SIGTERM)

                    def _on_sigterm(_signum, _frame):
                        heartbeat.stop.set()

                    signal.signal(signal.SIGTERM, _on_sigterm)
                    stack.callback(signal.signal, signal.SIGTERM, prev_sigterm)

                if reader_session.closing(starting=True):
                    raise ValueError('盘中缓存即将清理，取消本次启动')

                log_file = (private_dir / 'wtgo.log').open('wb')
                stack.callback(log_file.close)
                proc_env = wtgo_subprocess_env(runtime_dir, extra_dirs)
                proc_env['GUANHENG_WTGO_IPC_TOKEN'] = ipc.token
                proc = subprocess.Popen(
                    [str(wtgo_bin), 'gh-online', '--spec', str(spec_path)],
                    cwd=str(private_dir),
                    env=proc_env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    **({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {}),
                )
                heartbeat.native_started = True

                def _stop_proc():
                    try:
                        if proc.poll() is None:
                            try:
                                atomic_write_json(wtgo_stop_path, dict(requested_at=utc_now_iso()))
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=35.0)
                            except subprocess.TimeoutExpired:
                                if os.name == 'nt' and proc.poll() is None:
                                    try:
                                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                                    except (OSError, ValueError):
                                        pass
                                    try:
                                        proc.wait(timeout=5.0)
                                    except subprocess.TimeoutExpired:
                                        pass
                                if proc.poll() is None:
                                    proc.terminate()
                                    try:
                                        proc.wait(timeout=5.0)
                                    except subprocess.TimeoutExpired:
                                        proc.kill()
                                        try:
                                            proc.wait(timeout=2.0)
                                        except subprocess.TimeoutExpired:
                                            pass
                    finally:
                        if remote_tc is not None and not remote_tc._drain_event.is_set():
                            remote_tc.mark_drained(False)
                        if proc.poll() is not None and proc.returncode != 0 and heartbeat.fatal_error is None:
                            heartbeat.fatal_error = RuntimeError(
                                ipc.last_error or f'wtgo 在线进程异常退出 (exit={proc.returncode})'
                            )

                stack.callback(_stop_proc)
                deadline = monotonic() + max_run_seconds if max_run_seconds is not None else None
                try:
                    while not heartbeat.stop.wait(0.1):
                        heartbeat.check_stop_request()
                        if session.changed is not None and session.changed.is_set():
                            heartbeat.stop.set()
                        heartbeat.poll_channel_health()
                        if not heartbeat.stop.is_set() and reader_session.closing():
                            heartbeat.daily_stop = True
                            heartbeat.stop.set()
                        if proc.poll() is not None:
                            if proc.returncode != 0:
                                err = RuntimeError(
                                    ipc.last_error or f'wtgo 在线进程异常退出 (exit={proc.returncode})'
                                )
                                if heartbeat.fatal_error is None:
                                    heartbeat.fatal_error = err
                                if not heartbeat.stop.is_set():
                                    raise err
                            elif not heartbeat.stop.is_set():
                                raise RuntimeError(
                                    ipc.last_error or 'wtgo 在线进程在未收到停机请求时意外退出'
                                )
                            break
                        if deadline is not None and monotonic() >= deadline:
                            heartbeat.stop.set()
                except KeyboardInterrupt:
                    heartbeat.stop.set()

                if heartbeat.fatal_error is not None and (not go_running_box[0] or not self._exit_process):
                    raise heartbeat.fatal_error

        return dict(
            run_id=run_id,
            runtime_dir=str(private_dir),
            recovery_id=session.recovery_id,
            wt_config=wt_config,
            run_descriptor=run_descriptor,
        )

    def _assemble_wt_engine(
        self,
        *,
        manifest: StrategyManifest,
        session: DriverSession,
        market: dict,
        commodities_path: Path,
        contracts_path: Path,
        private_dir: Path,
        generated_dir: Path,
        lot: int,
        writable: bool,
        use_paper_channel: bool,
    ):
        from market_data import online_store
        from online_runtime import cta_filters

        os.chdir(private_dir)
        if self._engine_factory is None:
            for key, sub in (('parser_library', 'parsers'), ('trader_library', 'traders')):
                lib = self.driver.locate(session.deployment_path, session.deployment, key)
                Path(sub).mkdir(exist_ok=True)
                shutil.copy2(lib, Path(sub) / lib.name)

        cta = manifest.engine == 'cta'
        demos_dir = self.strategy_root / 'wtpy_demos'
        if not demos_dir.is_dir():
            demos_dir = self.repo_root / 'strategies/wtpy_demos'
        assets_dir = demos_dir / ('cta' if cta else 'hft')
        common_dir = demos_dir / 'common'
        log_tpl = assets_dir / 'logcfg.yaml'
        if not log_tpl.is_file():
            log_tpl = common_dir / 'logcfg.yaml'
        if log_tpl.is_file():
            shutil.copy2(log_tpl, private_dir / 'logcfg.yaml')

        if session.session_file is None:
            raise ValueError('在线运行缺少交易时段配置文件 cta_session_file')

        import yaml

        wt_config = yaml.safe_load((assets_dir / 'config.yaml').read_text(encoding='utf-8'))
        wt_config['basefiles'] = dict(
            commodity=str(commodities_path),
            contract=str(contracts_path),
            session=str(session.session_file),
        )
        wt_config['bspolicy'] = str((demos_dir / 'cta/actpolicy.yaml') if cta else (assets_dir / 'actpolicy.yaml'))
        wt_config['data']['store'] = online_store(market, wt_config['data']['store'])
        if 'align_by_section' in market:
            wt_config['data']['align_by_section'] = bool(market['align_by_section'])
        if cta:
            wt_config['env']['filters'] = cta_filters(private_dir)
            executors = yaml.safe_load((demos_dir / 'cta/executers.yaml').read_text(encoding='utf-8'))['executers']
            executors[0]['policy']['default']['lots'] = lot
            wt_config['executers'] = executors if (writable and not use_paper_channel) else []

        if self._engine_factory is not None:
            engine = self._engine_factory(manifest.engine, private_dir, generated_dir)
        else:
            from wtpy import EngineType, WtEngine

            engine = WtEngine(
                EngineType.ET_CTA if cta else EngineType.ET_HFT,
                logCfg='logcfg.yaml',
                genDir=str(generated_dir),
            )
        self.driver.configure_engine(
            engine, wt_config, session, writable,
            use_paper_channel=use_paper_channel,
            calendar=market['calendar'] if self._engine_factory is None else None,
        )

        native_json_path = private_dir / 'wt.json'
        native_json_path.write_text(json.dumps(wt_config), encoding='ascii')
        engine.init(str(common_dir), str(native_json_path))
        return wt_config, engine

    def _mount_strategies(self, *, engine, manifests, members, session, markets,
                          comm_rules, lot, writable, heartbeat, paper_channel, allocation_seeds,
                          online_bars_fn):
        prepared = []
        batches = {}
        for idx, member in enumerate(members):
            spec = manifests[member['strategy']]
            member_id = allocation_seeds[idx][0] if allocation_seeds else member.get('instance_name') or spec.id
            extra = dict(observe_only=not writable) if spec.engine == 'hft' else None
            user = instantiate_user_strategy(spec, member, lot=lot, extra_kwargs=extra)
            port = batch = None
            if paper_channel is not None:
                if isinstance(user, HostAwareStrategy):
                    port = MemberOrderPort(
                        paper_channel, member_id, member['instruments'], lot, heartbeat.allow_write,
                        lambda: (not heartbeat.check_stop_request() and not heartbeat.stop.is_set()
                                 and (session.changed is None or not session.changed.is_set())),
                    )
                elif callable(getattr(user, 'on_calculate', None)):
                    if len(member['instruments']) != 1:
                        raise ValueError('目标仓位合单成员须指定单个交易标的')
                    batch = (member['instruments'][0], member['parameters'].get('period'))
                    batches.setdefault(batch, []).append(member_id)
            prepared.append((spec, user, member_id, port, batch))

        def skip(reason):
            print('分账策略跳过', reason, flush=True)
            heartbeat.decision('skipped')

        coordinators = {
            key: AllocationBatchCoordinator(channel=paper_channel, member_ids=ids, std_code=key[0], lot=lot,
                                            allow_write_fn=heartbeat.allow_write, on_skip_fn=skip)
            for key, ids in batches.items()
        }
        adapters = []
        session_cfg = None
        if session.session_file is not None and Path(session.session_file).is_file():
            try:
                raw_sess = Path(session.session_file).read_bytes()
                try:
                    session_cfg = json.loads(raw_sess.decode('utf-8-sig'))
                except UnicodeDecodeError:
                    session_cfg = json.loads(raw_sess.decode('gbk'))
            except Exception as exc:
                import warnings
                warnings.warn(f'无法读取在线交易时段配置 {session.session_file}: {exc}', stacklevel=2)
                session_cfg = None
        if session_cfg is None:
            fallback_sess = self.repo_root / 'strategies/wtpy_demos/common/sessions.json'
            if fallback_sess.is_file():
                try:
                    raw_fb = fallback_sess.read_bytes()
                    try:
                        session_cfg = json.loads(raw_fb.decode('utf-8-sig'))
                    except UnicodeDecodeError:
                        session_cfg = json.loads(raw_fb.decode('gbk'))
                except Exception as exc:
                    import warnings
                    warnings.warn(f'无法读取默认交易时段配置 {fallback_sess}: {exc}', stacklevel=2)
        engine_align = bool(markets[prepared[0][0].id].get('align_by_section', False)) if prepared else False
        for spec, user, member_id, port, batch in prepared:
            if spec.engine == 'cta':
                def bars(ctx, code, period, count, cfg=markets[spec.id]):
                    return online_bars_fn(cfg, ctx, code, period, count)

                adapter = build_managed_cta_adapter(
                    user, mode='online', observe_only=not writable, heartbeat=heartbeat,
                    allow_write_fn=heartbeat.allow_write, online_bars_fn=bars,
                    commodity_rules=comm_rules, default_lot=lot,
                    allocation=coordinators.get(batch), member_id=member_id, order_port=port,
                    session_config=session_cfg,
                    calendar=markets[spec.id].get('calendar'),
                    align_by_section=engine_align,
                )
                engine.add_cta_strategy(adapter)
            else:
                adapter = build_managed_hft_adapter(
                    user, mode='online', observe_only=not writable, heartbeat=heartbeat,
                    allow_write_fn=heartbeat.allow_write, comm_rules=comm_rules,
                )
            adapters.append(adapter)
        return adapters


class BacktestRunner:
    """统一回测运行器：支持零副作用 ReplayTrace、回测后独立原价拼装与回调异常传播。"""

    def __init__(
        self,
        repo_root: Path | None = None,
        *,
        strategy_root: Path | None = None,
        check_backtest_fn=None,
    ):
        self.repo_root = Path(repo_root or Path(__file__).resolve().parents[2]).resolve()
        _ensure_strategies_on_path(self.repo_root)
        self.strategy_root = Path(strategy_root or (self.repo_root / 'strategies')).resolve()
        self._check_backtest_fn = check_backtest_fn

    @staticmethod
    def _populate_post_backtest_raw_bars(
        *,
        trace,
        instruments: list[str],
        period: str,
        start_dt: date | None,
        end_dt: date | None,
        market_cfg: dict | None,
        strategy_folder: Path,
    ) -> None:
        """回测完全结束后独立从本地历史源补齐未被策略直接请求过的原价 K 线（零回测期副作用）。"""
        if trace is None:
            return
        missing = [strip_exright_suffix(c) for c in instruments if strip_exright_suffix(c) not in trace.bars]
        if not missing or period == 'tick':
            return

        mode = (market_cfg or {}).get('mode')
        start_num = int(start_dt.strftime('%Y%m%d')) if start_dt else 0
        end_num = int(end_dt.strftime('%Y%m%d')) if end_dt else 99991231

        def _append_bar(code_key: str, stamp_str: str, prices_val: list[float]) -> None:
            key = stamp_str[:8] if trace.daily else stamp_str
            series = trace.bars.setdefault(code_key, {})
            if key not in series:
                trace.count += 1
            trace._aggregate(series, key, prices_val)
            if not trace.daily and trace.count > trace.MAX_ROWS:
                trace.daily = True
                for name, rows in trace.bars.items():
                    daily = {}
                    for minute, values in rows.items():
                        trace._aggregate(daily, minute[:8], values)
                    trace.bars[name] = daily

        if mode == 'sample_csv':
            storage_csv = strategy_folder.parent / 'storage/csv'
            for code in missing:
                csv_file = storage_csv / f'{code}_{period}.csv'
                if not csv_file.is_file():
                    continue
                with csv_file.open(encoding='utf-8-sig') as handle:
                    reader = csv.DictReader(handle)
                    for raw_row in reader:
                        row = {
                            (k or '').strip().strip('<>').lower(): (v or '').strip()
                            for k, v in raw_row.items()
                        }
                        raw_d_str = row.get('date', '')
                        if '-' in raw_d_str or '/' in raw_d_str:
                            d_parts = re.split(r'[-/]', raw_d_str)
                            if len(d_parts) != 3 or not all(p.isdigit() for p in d_parts):
                                continue
                            raw_d = int(d_parts[0]) * 10000 + int(d_parts[1]) * 100 + int(d_parts[2])
                        elif raw_d_str.isdigit():
                            raw_d = int(raw_d_str)
                        else:
                            continue
                        if not (start_num <= raw_d <= end_num):
                            continue
                        raw_t_str = row.get('time', '')
                        if raw_t_str and period != 'd1':
                            if ':' in raw_t_str:
                                t_parts = raw_t_str.split(':')
                                hm = int(t_parts[0]) * 100 + int(t_parts[1])
                            else:
                                hm = int(raw_t_str[:4])
                            stamp = f'{raw_d:08d}{hm:04d}'
                        else:
                            stamp = f'{raw_d:08d}'
                        prices = [float(row[k]) for k in ('open', 'high', 'low', 'close')]
                        _append_bar(code, stamp, prices)
            return

        storage_root = (market_cfg or {}).get('storage_root')
        if not storage_root:
            return
        dir_map = {'m1': 'min1', 'm5': 'min5', 'd1': 'day'}
        sub = dir_map.get(period)
        if not sub:
            return
        try:
            from wtpy.wrapper import WtDataHelper

            helper = WtDataHelper()
        except Exception:
            return

        for code in missing:
            parts = code.split('.')
            if len(parts) != 3:
                continue
            exchg, _, sym = parts
            dsb_path = Path(storage_root) / 'history/his' / sub / exchg / f'{sym}.dsb'
            if not dsb_path.is_file():
                continue
            try:
                kline = helper.read_dsb_bars(str(dsb_path))
            except Exception:
                continue
            if kline is None or not len(kline):
                continue
            arr = kline.ndarray
            for item in arr:
                if period == 'd1':
                    d_val = int(item['date'])
                    if not (start_num <= d_val <= end_num):
                        continue
                    stamp = f'{d_val:08d}'
                else:
                    # WT .dsb 分钟线 date 字段常见为 0，自然日编码在 time 字段 (action_date - 19900000) * 10000 + HHMM
                    stamp = f'{int(item["time"]) + 199000000000:012d}'
                    d_val = int(item['date']) or int(stamp[:8])
                    if not (start_num <= d_val <= end_num):
                        continue
                prices = [float(item['open']), float(item['high']), float(item['low']), float(item['close'])]
                _append_bar(code, stamp, prices)

    def _run_wtgo_backtest(
        self,
        *,
        manifest: StrategyManifest,
        resolved: dict,
        is_sample: bool,
        start_dt: date | None,
        end_dt: date | None,
        parsed_overrides,
        slippage: dict | None,
        deployment_path: str | Path | None,
        market_data_config: str | Path | None,
        record_trace: bool,
    ) -> dict:
        from collections import deque
        import math
        import subprocess
        from backtest_paths import ReplayTrace, backtest_run
        from market_data import configure_backtest, market_config
        from .wtgo_ipc import ConfigCaptureEngine, build_wtgo_bt_config
        from .wtgo_runtime import porter_library_path, resolve_wt_runtime_dir, resolve_wtgo_binary, wtgo_subprocess_env

        wtgo_bin = resolve_wtgo_binary(self.repo_root)
        runtime_dir = resolve_wt_runtime_dir(self.repo_root, kind='backtest')
        bt_lib = porter_library_path(runtime_dir, 'backtest')

        if is_sample:
            comm_rel = 'wtpy_demos/common/etf_comms.json' if manifest.engine == 'cta' else 'wtpy_demos/common/commodities.json'
            comm_path = self.strategy_root / comm_rel
            if not comm_path.is_file():
                comm_path = self.repo_root / 'strategies' / comm_rel
            comm_rules, spot_lots = load_commodity_rules(comm_path) if comm_path.is_file() else ({}, {1})
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 1
        else:
            comm_path = self.strategy_root / 'wtpy_demos/common/qmt_commodities.json'
            if not comm_path.is_file():
                comm_path = self.repo_root / 'strategies/wtpy_demos/common/qmt_commodities.json'
            comm_rules, spot_lots = load_commodity_rules(comm_path) if comm_path.is_file() else ({}, {100})
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 100
        _ = comm_rules

        period = (
            'tick'
            if manifest.engine == 'hft'
            else resolved['parameters'].get('period', manifest.fields.get('period', {}).get('default', 'd1'))
        )
        demos_dir = self.strategy_root / 'wtpy_demos'
        if not demos_dir.is_dir():
            demos_dir = self.repo_root / 'strategies/wtpy_demos'
        assets_dir = manifest.folder if (manifest.folder / 'configbt.yaml').is_file() else (demos_dir / ('hft' if manifest.engine == 'hft' else 'cta'))
        log_cfg_src = demos_dir / 'common/logcfgbt.yaml'

        instance_name = resolved.get('instance_name') or manifest.id
        resolved_for_settings = dict(resolved, engine=manifest.engine.upper(), strategy_version=manifest.version)
        for cap_key in ('initial_capital_cny', 'capital', 'initial_cash', 'allocation_cash'):
            raw_cap = (resolved.get('parameters') or {}).get(cap_key)
            if raw_cap is None or isinstance(raw_cap, bool):
                continue
            try:
                parsed_cap = float(raw_cap)
            except (TypeError, ValueError):
                continue
            if math.isfinite(parsed_cap) and parsed_cap > 0:
                resolved_for_settings.setdefault('initial_capital_cny', str(raw_cap))
                break

        previous_cwd = Path.cwd()
        with backtest_run(instance_name) as out_dir, ExitStack() as stack:
            if is_sample:
                sample_work = out_dir / '.sample-work'
                stack.callback(lambda p=sample_work: shutil.rmtree(p, ignore_errors=True))
            stack.callback(lambda: os.chdir(previous_cwd))
            log_cfg_dst = out_dir / 'logcfgbt.yaml'
            if log_cfg_src.is_file():
                shutil.copy2(log_cfg_src, log_cfg_dst)
            else:
                log_cfg_dst.write_text('root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n', encoding='utf-8')

            run_cwd = out_dir
            effective_assets = assets_dir
            if is_sample:
                sample_work = out_dir / '.sample-work'
                sample_strat_dir = sample_work / 'strategy'
                sample_storage = sample_work / 'storage'
                sample_strat_dir.mkdir(parents=True, exist_ok=True)
                (sample_storage / 'his').mkdir(parents=True, exist_ok=True)
                cfg_src = assets_dir / 'configbt.yaml'
                if cfg_src.is_file():
                    shutil.copy2(cfg_src, sample_strat_dir / 'configbt.yaml')

                def _link_or_copy_dir(src: Path, dst: Path) -> None:
                    if not src.is_dir() or dst.exists():
                        return
                    try:
                        os.symlink(src.resolve(), dst, target_is_directory=True)
                    except OSError:
                        shutil.copytree(src, dst)

                _link_or_copy_dir(demos_dir / 'common', sample_work / 'common')
                _link_or_copy_dir(demos_dir / 'storage/csv', sample_storage / 'csv')
                _link_or_copy_dir(demos_dir / 'storage/bin', sample_storage / 'bin')
                run_cwd = sample_strat_dir
                effective_assets = sample_strat_dir

            md_cfg_path = Path(market_data_config).resolve(strict=True) if market_data_config else None
            if deployment_path is not None:
                deployment_path = Path(deployment_path).expanduser().resolve()
            os.chdir(run_cwd)

            if md_cfg_path is None and manifest.market_data.get('mode') == 'wt_local':
                try:
                    dep_p = resolve_deployment_path(
                        strategy_folder=manifest.folder,
                        strategy_root=self.strategy_root,
                        explicit_deployment=deployment_path,
                    )
                    dep_c = load_deployment_config(dep_p)
                    _, st_root, cal_f, sess_f, _ = QmtProxyDriver._resolve_market_and_state_paths(
                        dep_p, dep_c, None, self.repo_root
                    )
                    synth_md = out_dir / '.market-data-bt.json'
                    atomic_write_json(
                        synth_md,
                        dict(
                            storage_root=str(st_root),
                            calendar_file=str(cal_f),
                            **({'session_file': str(sess_f)} if sess_f else {}),
                        ),
                    )
                    md_cfg_path = synth_md
                except Exception:
                    pass

            args_ns = SimpleNamespace(start=start_dt, end=end_dt, market_data_config=md_cfg_path)
            compat_manifest = dict(
                manifest.data,
                backtest=dict(
                    instruments=resolved['instruments'],
                    start=(start_dt.isoformat() if start_dt else (manifest.start or '')),
                    end=(end_dt.isoformat() if end_dt else (manifest.end or '')),
                    market_data=manifest.market_data,
                ),
            )
            capture = ConfigCaptureEngine()
            bt_info = configure_backtest(
                capture,
                compat_manifest,
                resolved_for_settings,
                args_ns,
                out_dir,
                assets=effective_assets,
            )
            # Ensure run-settings.json carries engine/version even if configure_backtest received overrides.
            settings_path = out_dir / 'run-settings.json'
            if settings_path.is_file():
                saved_settings = read_json(settings_path) or {}
                saved_settings.setdefault('engine', manifest.engine.upper())
                saved_settings.setdefault('strategy_version', manifest.version)
                if 'initial_capital_cny' in resolved_for_settings:
                    saved_settings.setdefault('initial_capital_cny', resolved_for_settings['initial_capital_cny'])
                settings_path.write_text(json.dumps(saved_settings, ensure_ascii=False, indent=2), encoding='utf8')

            if capture.config_data is None:
                raise RuntimeError('configure_backtest 未生成有效回测配置')
            wt_bt_cfg = build_wtgo_bt_config(
                capture.config_data,
                effective_assets,
                engine_kind=manifest.engine,
                stime=capture.stime,
                etime=capture.etime,
                enable_tick=manifest.engine == 'hft',
            )
            wt_bt_path = out_dir / 'configbt_gh.json'
            wt_bt_path.write_text(json.dumps(wt_bt_cfg, indent=2), encoding='utf-8')

            effective_comm = Path(wt_bt_cfg.get('replayer', {}).get('basefiles', {}).get('commodity') or comm_path)
            slp = resolved.get('slippage') or dict(value=0, unit='ticks')
            replayer_cfg = wt_bt_cfg.get('replayer') or {}
            job_meta_path = out_dir / '.guanheng-job.json'
            job_meta = read_json(job_meta_path) if job_meta_path.is_file() else None
            job_id = (job_meta or {}).get('key', '') or os.environ.get('GUANHENG_BACKTEST_JOB_ID', '')
            initial_capital: float | None = None
            raw_initial_cap = resolved_for_settings.get('initial_capital_cny')
            if raw_initial_cap is not None and not isinstance(raw_initial_cap, bool):
                try:
                    parsed_cap = float(raw_initial_cap)
                    if math.isfinite(parsed_cap) and parsed_cap > 0:
                        initial_capital = parsed_cap
                except (TypeError, ValueError):
                    pass
            gh_spec = dict(
                runtime_dir=str(runtime_dir),
                library_path=str(bt_lib),
                work_dir=str(run_cwd),
                out_dir=str(out_dir),
                wt_config_path=str(wt_bt_path),
                log_config_path=str(log_cfg_dst),
                commodity_file=str(effective_comm),
                stime=int(replayer_cfg.get('stime') or 0),
                etime=int(replayer_cfg.get('etime') or 0),
                enable_tick=bool(replayer_cfg.get('tick', False)),
                replay_progress_path=str(out_dir / 'replay-progress.json') if record_trace else '',
                job_id=job_id,
                **({'initial_capital': initial_capital} if initial_capital is not None else {}),
                member=dict(
                    instance_name=instance_name,
                    strategy_id=manifest.id,
                    entrypoint=manifest.entrypoint,
                    engine=manifest.engine,
                    instruments=list(resolved['instruments']),
                    lot=lot,
                    slippage=int(slp.get('value', 0)),
                    ratio_slippage=slp.get('unit') == 'bps',
                    parameters=dict(resolved.get('parameters') or {}),
                ),
            )
            spec_path = out_dir / 'gh-wtgo-bt.json'
            atomic_write_json(spec_path, gh_spec)

            tail_lines: deque[str] = deque(maxlen=200)
            import math
            raw_idle = (
                os.environ.get('GUANHENG_WTGO_BACKTEST_IDLE_TIMEOUT_SEC')
                or os.environ.get('GUANHENG_WTGO_BACKTEST_TIMEOUT_SEC')
                or '600'
            )
            try:
                idle_timeout = float(raw_idle)
                if not math.isfinite(idle_timeout):
                    idle_timeout = 600.0
            except (TypeError, ValueError):
                idle_timeout = 600.0
            proc = subprocess.Popen(
                [str(wtgo_bin), 'gh-backtest', '--spec', str(spec_path)],
                cwd=str(run_cwd),
                env=wtgo_subprocess_env(runtime_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                **({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {}),
            )

            term_lock = Lock()

            def _terminate_bt_proc() -> None:
                with term_lock:
                    if proc.poll() is not None:
                        return
                    if os.name == 'nt':
                        try:
                            proc.send_signal(signal.CTRL_BREAK_EVENT)
                        except (OSError, ValueError):
                            pass
                        try:
                            proc.wait(timeout=5.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except (OSError, ValueError):
                            pass
                        try:
                            proc.wait(timeout=5.0)
                        except (subprocess.TimeoutExpired, OSError):
                            try:
                                proc.kill()
                            except (OSError, ValueError):
                                pass
                            try:
                                proc.wait(timeout=2.0)
                            except (subprocess.TimeoutExpired, OSError):
                                pass

            timed_out = [False]
            last_output = [monotonic()]
            done_event = Event()
            watchdog: Thread | None = None
            if idle_timeout > 0:
                poll_interval = min(0.5, max(0.05, idle_timeout / 4.0))

                def _watch_idle() -> None:
                    while not done_event.wait(poll_interval):
                        if proc.poll() is not None:
                            return
                        if monotonic() - last_output[0] >= idle_timeout:
                            timed_out[0] = True
                            _terminate_bt_proc()
                            return

                watchdog = Thread(target=_watch_idle, daemon=True)
                watchdog.start()
            try:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        last_output[0] = monotonic()
                        tail_lines.append(line)
                        sys.stdout.write(line)
                        sys.stdout.flush()
                returncode = proc.wait()
            except BaseException:
                _terminate_bt_proc()
                raise
            finally:
                done_event.set()
                if watchdog is not None:
                    watchdog.join(timeout=1.0)
                if proc.stdout is not None:
                    proc.stdout.close()
            if timed_out[0]:
                raise TimeoutError(f'wtgo 回测无输出超时 ({idle_timeout:g}s)')
            if returncode != 0:
                err_tail = ''.join(tail_lines).strip()[-2000:]
                raise RuntimeError(f'wtgo 回测失败 (exit={returncode}): {err_tail}')

            if record_trace:
                trace = ReplayTrace(out_dir, period)
                shared_loaded = read_json(md_cfg_path) if md_cfg_path and md_cfg_path.is_file() else None
                resolved_mcfg = market_config(compat_manifest, 'backtest', resolved, shared_loaded)

                def _date_from_wt_stamp(val) -> date | None:
                    if not val:
                        return None
                    text = str(int(val))
                    if len(text) < 8 or not text[:8].isdigit():
                        return None
                    try:
                        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
                    except ValueError:
                        return None

                eff_start_dt = start_dt or _date_from_wt_stamp(replayer_cfg.get('stime'))
                eff_end_dt = end_dt or _date_from_wt_stamp(replayer_cfg.get('etime'))
                self._populate_post_backtest_raw_bars(
                    trace=trace,
                    instruments=resolved['instruments'],
                    period=period,
                    start_dt=eff_start_dt,
                    end_dt=eff_end_dt,
                    market_cfg=resolved_mcfg,
                    strategy_folder=run_cwd,
                )
                trace.finish()

            return dict(output_dir=str(out_dir), replay=bt_info, settings=resolved)

    def run(
        self,
        strategy_id: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        params=None,
        deployment_path: str | Path | None = None,
        market_data_config: str | Path | None = None,
        slippage: dict | None = None,
        record_trace: bool = True,
    ) -> dict:
        discovered = discover_strategies(self.strategy_root)
        if strategy_id not in discovered:
            raise LookupError(f'未找到已登记的策略: {strategy_id}')
        manifest = StrategyManifest(discovered[strategy_id], strategy_id, 'backtest')

        parsed_overrides = load_params_argument(params) if isinstance(params, (str, Path)) else params
        launch_target = (
            parsed_overrides.get('launch_target')
            if isinstance(parsed_overrides, dict) and isinstance(parsed_overrides.get('launch_target'), dict)
            else None
        )
        resolved = manifest.resolve_settings(parsed_overrides)
        if slippage is not None:
            resolved['slippage'] = normalize_slippage(slippage)
        elif 'slippage' not in resolved and manifest.engine == 'cta':
            resolved['slippage'] = dict(value=0, unit='ticks')

        explicit_start = date.fromisoformat(start) if isinstance(start, str) else start
        explicit_end = date.fromisoformat(end) if isinstance(end, str) else end
        if bool(explicit_start) != bool(explicit_end):
            raise ValueError('请同时提供有效的回测起止日期')

        is_sample = manifest.market_data.get('mode') == 'sample_csv'
        start_dt = explicit_start if (explicit_start or is_sample) else (
            date.fromisoformat(manifest.start) if manifest.start else None
        )
        end_dt = explicit_end if (explicit_end or is_sample) else (
            date.fromisoformat(manifest.end) if manifest.end else None
        )
        if bool(start_dt) != bool(end_dt) or (start_dt and end_dt and start_dt > end_dt):
            raise ValueError('请同时提供有效的回测起止日期，且开始日期不得晚于结束日期')

        if manifest.runtime == 'wtgo':
            return self._run_wtgo_backtest(
                manifest=manifest,
                resolved=resolved,
                is_sample=is_sample,
                start_dt=start_dt,
                end_dt=end_dt,
                parsed_overrides=parsed_overrides,
                slippage=slippage,
                deployment_path=deployment_path,
                market_data_config=market_data_config,
                record_trace=record_trace,
            )

        from backtest_paths import ReplayTrace, backtest_run, check_backtest
        from market_data import configure_backtest

        if self._check_backtest_fn is not None:
            self._check_backtest_fn()
        else:
            check_backtest()

        from wtpy import EngineType, WtBtEngine

        if is_sample:
            # sample_csv 回测使用策略目录 configbt.yaml 引用的示例品种表（CTA 用 etf_comms.json，HFT 用 commodities.json），
            # 避免与实盘 qmt_commodities.json（minlots=100）口径冲突。
            comm_rel = 'wtpy_demos/common/etf_comms.json' if manifest.engine == 'cta' else 'wtpy_demos/common/commodities.json'
            sample_comm = self.strategy_root / comm_rel
            if not sample_comm.is_file():
                sample_comm = self.repo_root / 'strategies' / comm_rel
            comm_rules, spot_lots = load_commodity_rules(sample_comm) if sample_comm.is_file() else ({}, {1})
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 1
        else:
            comm_path = self.strategy_root / 'wtpy_demos/common/qmt_commodities.json'
            if not comm_path.is_file():
                comm_path = self.repo_root / 'strategies/wtpy_demos/common/qmt_commodities.json'
            comm_rules, spot_lots = load_commodity_rules(comm_path) if comm_path.is_file() else ({}, {100})
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 100

        user_stra = instantiate_user_strategy(manifest, resolved, lot=lot)
        period = (
            'tick'
            if manifest.engine == 'hft'
            else resolved['parameters'].get('period', manifest.fields.get('period', {}).get('default', 'd1'))
        )
        demos_dir = self.strategy_root / 'wtpy_demos'
        if not demos_dir.is_dir():
            demos_dir = self.repo_root / 'strategies/wtpy_demos'
        assets_dir = manifest.folder if (manifest.folder / 'configbt.yaml').is_file() else (demos_dir / ('hft' if manifest.engine == 'hft' else 'cta'))
        log_cfg_src = demos_dir / 'common/logcfgbt.yaml'

        previous_cwd = Path.cwd()
        with backtest_run(user_stra.name()) as out_dir, ExitStack() as stack:
            if is_sample:
                # 先注册 rmtree 再注册 chdir（LIFO 退栈顺序：先切回 previous_cwd，再删 .sample-work，避免 Windows 占用）
                sample_work = out_dir / '.sample-work'
                stack.callback(lambda p=sample_work: shutil.rmtree(p, ignore_errors=True))
            stack.callback(lambda: os.chdir(previous_cwd))
            if log_cfg_src.is_file():
                shutil.copy2(log_cfg_src, out_dir / 'logcfgbt.yaml')

            # WT 的 BtLogs 使用相对路径。每次正式回测在独立输出目录运行，策略目录可只读。
            run_cwd = out_dir
            effective_assets = assets_dir
            if is_sample:
                # 隔离每次示例回测的自动生成 DSB 缓存目录，避免并发竞争或误读共享目录旧缓存
                sample_work = out_dir / '.sample-work'
                sample_strat_dir = sample_work / 'strategy'
                sample_storage = sample_work / 'storage'
                sample_strat_dir.mkdir(parents=True, exist_ok=True)
                (sample_storage / 'his').mkdir(parents=True, exist_ok=True)
                cfg_src = assets_dir / 'configbt.yaml'
                if cfg_src.is_file():
                    shutil.copy2(cfg_src, sample_strat_dir / 'configbt.yaml')

                def _link_or_copy_dir(src: Path, dst: Path) -> None:
                    if not src.is_dir() or dst.exists():
                        return
                    try:
                        os.symlink(src.resolve(), dst, target_is_directory=True)
                    except OSError:
                        shutil.copytree(src, dst)

                _link_or_copy_dir(demos_dir / 'common', sample_work / 'common')
                _link_or_copy_dir(demos_dir / 'storage/csv', sample_storage / 'csv')
                _link_or_copy_dir(demos_dir / 'storage/bin', sample_storage / 'bin')
                run_cwd = sample_strat_dir
                effective_assets = sample_strat_dir

            md_cfg_path = Path(market_data_config).resolve(strict=True) if market_data_config else None
            if deployment_path is not None:
                deployment_path = Path(deployment_path).expanduser().resolve()
            os.chdir(run_cwd)
            engine = WtBtEngine(
                EngineType.ET_CTA if manifest.engine == 'cta' else EngineType.ET_HFT,
                logCfg=str(out_dir / 'logcfgbt.yaml') if (out_dir / 'logcfgbt.yaml').is_file() else '../common/logcfgbt.yaml',
                outDir=str(out_dir),
            )
            stack.callback(engine.release_backtest)

            if md_cfg_path is None and manifest.market_data.get('mode') == 'wt_local':
                try:
                    dep_p = resolve_deployment_path(
                        strategy_folder=manifest.folder,
                        strategy_root=self.strategy_root,
                        explicit_deployment=deployment_path,
                    )
                    dep_c = load_deployment_config(dep_p)
                    _, st_root, cal_f, sess_f, _ = QmtProxyDriver._resolve_market_and_state_paths(
                        dep_p, dep_c, None, self.repo_root
                    )
                    synth_md = out_dir / '.market-data-bt.json'
                    atomic_write_json(
                        synth_md,
                        dict(
                            storage_root=str(st_root),
                            calendar_file=str(cal_f),
                            **({'session_file': str(sess_f)} if sess_f else {}),
                        ),
                    )
                    md_cfg_path = synth_md
                except Exception:
                    pass

            args_ns = SimpleNamespace(
                start=start_dt,
                end=end_dt,
                market_data_config=md_cfg_path,
            )
            compat_manifest = dict(
                manifest.data,
                backtest=dict(
                    instruments=resolved['instruments'],
                    start=(start_dt.isoformat() if start_dt else (manifest.start or '')),
                    end=(end_dt.isoformat() if end_dt else (manifest.end or '')),
                    market_data=manifest.market_data,
                ),
            )
            values_for_cfg = resolved if (parsed_overrides is not None or slippage is not None) else None
            bt_info = configure_backtest(
                engine,
                compat_manifest,
                values_for_cfg,
                args_ns,
                out_dir,
                assets=effective_assets,
            )
            settings_path = out_dir / 'run-settings.json'
            if settings_path.is_file():
                saved_settings = read_json(settings_path)
                if isinstance(saved_settings, dict):
                    changed = False
                    if saved_settings.get('engine') is None:
                        saved_settings['engine'] = manifest.engine.upper()
                        changed = True
                    if saved_settings.get('strategy_version') is None:
                        saved_settings['strategy_version'] = manifest.version
                        changed = True
                    if changed:
                        settings_path.write_text(
                            json.dumps(saved_settings, ensure_ascii=False, indent=2),
                            encoding='utf8',
                        )

            def _load_json_encoding(p: Path):
                raw_b = p.read_bytes()
                try:
                    return json.loads(raw_b.decode('utf-8-sig'))
                except UnicodeDecodeError:
                    return json.loads(raw_b.decode('gbk'))

            def _resolve_rel(raw_p, base_dir: Path) -> Path | None:
                if not raw_p:
                    return None
                cand = Path(raw_p)
                return cand if cand.is_absolute() else (base_dir / cand).resolve()

            trace = ReplayTrace(out_dir, period) if record_trace else None
            bt_session_cfg = None
            bt_calendar_cfg = None
            bt_align_by_section = False
            if md_cfg_path and md_cfg_path.is_file():
                try:
                    loaded_md = _load_json_encoding(md_cfg_path)
                    sess_path = _resolve_rel(loaded_md.get('session_file'), md_cfg_path.parent)
                    cal_path = _resolve_rel(loaded_md.get('calendar_file'), md_cfg_path.parent)
                    if sess_path and sess_path.is_file():
                        bt_session_cfg = _load_json_encoding(sess_path)
                    if cal_path and cal_path.is_file():
                        bt_calendar_cfg = _load_json_encoding(cal_path)
                    if 'align_by_section' in loaded_md:
                        bt_align_by_section = bool(loaded_md['align_by_section'])
                except Exception as exc:
                    import warnings
                    warnings.warn(f'无法读取回测交易时段/日历配置 {md_cfg_path}: {exc}', stacklevel=2)
            bt_cfg_path = effective_assets / 'configbt.yaml'
            if bt_cfg_path.is_file():
                try:
                    import yaml
                    bt_yaml = yaml.safe_load(bt_cfg_path.read_text(encoding='utf-8')) or {}
                    replayer_cfg = bt_yaml.get('replayer') or {}
                    basefiles = replayer_cfg.get('basefiles') or {}
                    if bt_session_cfg is None:
                        sess_from_yaml = _resolve_rel(basefiles.get('session'), bt_cfg_path.parent)
                        if sess_from_yaml and sess_from_yaml.is_file():
                            bt_session_cfg = _load_json_encoding(sess_from_yaml)
                    if bt_calendar_cfg is None:
                        hol_from_yaml = _resolve_rel(basefiles.get('holiday'), bt_cfg_path.parent)
                        if hol_from_yaml and hol_from_yaml.is_file():
                            loaded_hol = _load_json_encoding(hol_from_yaml)
                            if isinstance(loaded_hol, dict) and loaded_hol:
                                bt_calendar_cfg = loaded_hol
                    wt_align = bool(replayer_cfg.get('align_by_section', False))
                    if bt_align_by_section != wt_align and 'align_by_section' in replayer_cfg:
                        bt_align_by_section = wt_align
                    elif bt_align_by_section and not wt_align:
                        import warnings
                        warnings.warn(
                            f'align_by_section=True 未在原生 {bt_cfg_path} 启用，按原生口径回退 False',
                            stacklevel=2,
                        )
                        bt_align_by_section = False
                    else:
                        bt_align_by_section = wt_align
                except Exception as exc:
                    import warnings
                    warnings.warn(f'无法解析 {bt_cfg_path} 的时段/对齐配置: {exc}', stacklevel=2)
            if bt_session_cfg is None:
                fallback_sess = demos_dir / 'common/sessions.json'
                if fallback_sess.is_file():
                    try:
                        bt_session_cfg = _load_json_encoding(fallback_sess)
                    except Exception as exc:
                        import warnings
                        warnings.warn(f'无法读取默认交易时段配置 {fallback_sess}: {exc}', stacklevel=2)
            if manifest.engine == 'cta':
                adapter = build_managed_cta_adapter(
                    user_stra,
                    mode='backtest',
                    commodity_rules=comm_rules,
                    default_lot=lot,
                    replay_trace=trace,
                    session_config=bt_session_cfg,
                    calendar=bt_calendar_cfg,
                    align_by_section=bt_align_by_section,
                )
                slp = resolved.get('slippage') or dict(value=0, unit='ticks')
                engine.set_cta_strategy(
                    adapter,
                    slippage=slp.get('value', 0),
                    isRatioSlp=slp.get('unit') == 'bps',
                )
            else:
                adapter = build_managed_hft_adapter(
                    user_stra,
                    mode='backtest',
                    replay_trace=trace,
                    comm_rules=comm_rules,
                )
                engine.set_hft_strategy(adapter)

            engine.run_backtest()
            adapter.raise_if_failed()

            if trace is not None:
                shared_loaded = read_json(md_cfg_path) if md_cfg_path and md_cfg_path.is_file() else None
                from market_data import market_config

                resolved_mcfg = market_config(compat_manifest, 'backtest', resolved, shared_loaded)
                self._populate_post_backtest_raw_bars(
                    trace=trace,
                    instruments=resolved['instruments'],
                    period=period,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    market_cfg=resolved_mcfg,
                    strategy_folder=run_cwd,
                )
                trace.finish()

            return dict(output_dir=str(out_dir), replay=bt_info, settings=resolved)
