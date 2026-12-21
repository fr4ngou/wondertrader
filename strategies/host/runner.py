"""L3 统一运行时宿主（OnlineRunner 与 BacktestRunner）。"""
from __future__ import annotations

from contextlib import ExitStack, closing
import csv
from datetime import date, datetime, time as dt_time, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
from threading import Condition, Event, Lock, Thread, current_thread, main_thread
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
    """为 PaperChannel 与 resonance_v1 Account 提供与 online_runtime.Launch 兼容的实时身份校验接口。"""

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
        keep_market_on_day_change: bool = True,
        interval: float = 5.0,
    ):
        self.run_id = run_id
        self.runs_root = Path(runs_root).resolve()
        self.run_dir = self.runs_root / run_id
        self.target = self.run_dir / 'status.json'
        self.state_db = Path(state_db)
        self.identity_digest = identity_digest
        self.interval = interval
        self.keep_market_on_day_change = keep_market_on_day_change

        self.stop = Event()
        self.stop_operation_id: str | None = None
        self.account_day_changed = False
        self.channel_failed = False
        self.fatal_error: BaseException | None = None
        self.native_started = False
        self.drained = False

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
        if day == -3 and self.keep_market_on_day_change:
            self.account_day_changed = True
            return False
        if day < 0 and not self.stop.is_set():
            self.channel_failed = True
            self.stop.set()
            return False
        return day > 0 and not self.account_day_changed

    def allow_write(self) -> bool:
        self.check_stop_request()
        if self.stop.is_set() or self._driver is None or self._session is None:
            return False
        if not self.poll_channel_health():
            return False
        ok = self._driver.allow_write(
            self._session,
            stop_requested=self.stop.is_set(),
            account_day_changed=self.account_day_changed,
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
                        account_day_changed=self.account_day_changed,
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
                self.update(runtime_state='stopping')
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
    # 通用规则：支持 strategy.json position_policy=="paper_allocation" 或参数中包含 allocation_cash / initial_cash / use_allocation
    policies = manifest.member_manifests

    def _member_amount(row: dict) -> float | int | None:
        p = row.get('parameters') or {}
        if p.get('use_allocation') is True:
            return p.get('capital')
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
        if launch_target is not None and launch_target.get('automation_only'):
            if writable and dep_cfg.get('trade_route') == 'qmt_counter':
                raise ValueError('定时自动任务禁止进入券商柜台实盘路由 qmt_counter')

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
                if launch_target.get('automation_only') and exec_mode not in ('read_only', 'local_paper'):
                    raise ValueError('定时自动任务禁止进入实盘柜台执行，已阻断启动')
                pinned_expected = launch_target.get('expected')
                if isinstance(pinned_expected, dict) and session.expected != pinned_expected:
                    raise ValueError('实际交易账户或路由代次与启动确认目标不符，已阻断启动')
                pinned_rec = launch_target.get('recovery_id')
                if isinstance(pinned_expected, dict) and pinned_rec and session.recovery_id != pinned_rec:
                    raise ValueError('实际恢复目录身份与启动确认目标不符，已阻断启动')
            cta = manifest.engine == 'cta'
            keep_market_cross_day = cta or not writable

            heartbeat = HostHeartbeat(
                run_id=run_id,
                runs_root=runs_root,
                state_db=private_dir / 'commands.sqlite',
                identity_digest=session.identity_digest,
                execution_mode=exec_mode,
                launch_source=launch_source,
                keep_market_on_day_change=keep_market_cross_day,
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
                calendar_file=str(session.calendar_file),
                **({'session_file': str(session.session_file)} if session.session_file else {}),
            )
            from market_data import market_config, online_bars

            # 各策略独立校验行情需求，单进程共用原价历史，按需附加复权因子。
            markets = {
                key: market_config(dict(id=key, engine=spec.engine, online=dict(market_data=spec.market_data)),
                                   'online', dep_cfg, shared_stub, shared_calendar=True)
                for key, spec in manifests.items()
            }
            loader_spec = manifests.get('resonance_v1', manifest)
            base_spec = next((m for m in manifests.values() if m.id != 'resonance_v1'), manifest)
            commodities_path, contracts_path = self._resolve_basefiles(base_spec, dep_path, dep_cfg)
            comm_rules, spot_lots = load_commodity_rules(commodities_path)
            lot = next(iter(spot_lots)) if len(spot_lots) == 1 else 100
            if self.driver.name == 'qmt_proxy' and base_spec.id != 'resonance_v1' and contracts_path.is_file():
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
                    if manifest.id == 'resonance_v1':
                        self._verify_resonance_baseline(session, private_dir)
                    else:
                        baseline = self.driver.query_positions(session)
                        self.driver.verify_strict_baseline(
                            baseline=baseline,
                            generated_dir=generated_dir,
                            member_names=member_names,
                            engine=manifest.engine,
                        )

            wt_config, engine, custom_loader = self._assemble_wt_engine(
                manifest=loader_spec,
                session=session,
                market=markets[loader_spec.id],
                commodities_path=commodities_path,
                contracts_path=contracts_path,
                private_dir=private_dir,
                generated_dir=generated_dir,
                lot=lot,
                writable=writable,
                use_paper_channel=paper_channel is not None,
                keep_market_cross_day=keep_market_cross_day,
            )

            adapters = self._mount_strategies(
                engine=engine,
                manifests=manifests,
                members=members,
                session=session,
                private_dir=private_dir,
                markets=markets,
                history_days=dep_cfg.get("history_days"),
                comm_rules=comm_rules,
                lot=lot,
                writable=writable,
                heartbeat=heartbeat,
                paper_channel=paper_channel,
                allocation_seeds=allocation_seeds,
                custom_loader=custom_loader,
                online_bars_fn=online_bars,
                stack=stack,
            )

            # 必须在 _mount_strategies（含 resonance_v1 state.sqlite）之后入栈，
            # 确保停机退栈时先完成回调排空与通道关闭，再关闭策略私有 SQLite 与账户排他锁。
            heartbeat.start_background()
            stack.push(lambda exc_t, exc_v, _tb: (heartbeat.shutdown_and_drain(exc_t, exc_v), False)[1])

            # 提交 WT 配置并绑定交易通道
            heartbeat.check_stop_request()
            if not heartbeat.stop.is_set():
                self.driver.check_runtime_alive(session)
                if paper_channel is None:
                    session.trader_channel = self._open_trader_channel(dep_path, dep_cfg, private_dir, run_id)
                heartbeat.native_started = True
                engine.commitConfig()
                if manifest.engine == 'hft':
                    for adapter in adapters:
                        engine.add_hft_strategy(adapter, trader='qmt')
                if paper_channel is None and session.trader_channel.state() < 0:
                    raise RuntimeError('未加载本次运行的交易插件')

                if writable and paper_channel is None:
                    # 六步交接步骤 ③ 复核 + ④ & ⑤：插件已打开 commands.sqlite，再次确认零挂单与基线后提交 last-writer.json
                    if manifest.id == 'resonance_v1':
                        self._verify_resonance_baseline(session, private_dir)
                    else:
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
                            if cta:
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

    def _resolve_basefiles(self, manifest: StrategyManifest, dep_path: Path, dep_cfg: dict) -> tuple[Path, Path]:
        if manifest.id == 'resonance_v1':
            default_comm = manifest.folder / 'basefiles/commodities.json'
            default_cont = manifest.folder / 'basefiles/contracts.json'
        else:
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
        keep_market_cross_day: bool,
    ):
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
        log_tpl = (
            self.repo_root / 'dist/WtRunnerCta/logcfg.yaml'
            if manifest.id == 'resonance_v1' and (self.repo_root / 'dist/WtRunnerCta/logcfg.yaml').is_file()
            else (assets_dir / 'logcfg.yaml' if (assets_dir / 'logcfg.yaml').is_file() else common_dir / 'logcfg.yaml')
        )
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
        wt_config['data']['store'].update(
            path=str(market['storage_root'] / 'work/market'),
            his_path=str(market['storage_root'] / 'history/his'),
        )
        wt_config['env']['product']['rollover'] = True
        if cta:
            wt_config['env']['filters'] = cta_filters(private_dir)
            executors = yaml.safe_load((demos_dir / 'cta/executers.yaml').read_text(encoding='utf-8'))['executers']
            executors[0]['policy']['default']['lots'] = lot
            wt_config['executers'] = executors if (writable and not use_paper_channel) else []

        custom_loader = None
        if self._engine_factory is not None:
            engine = self._engine_factory(manifest.engine, private_dir, generated_dir)
        else:
            from wtpy import EngineType, WtEngine

            engine = WtEngine(
                EngineType.ET_CTA if cta else EngineType.ET_HFT,
                logCfg='logcfg.yaml',
                genDir=str(generated_dir),
            )
        if manifest.id == 'resonance_v1':
            custom_loader = self._build_resonance_live_loader(engine, session, market, manifest)
        self.driver.configure_engine(
            engine, wt_config, session, writable,
            keep_market_on_day_change=keep_market_cross_day,
            use_paper_channel=use_paper_channel,
            calendar=market['calendar'] if self._engine_factory is None else None,
            custom_loader=custom_loader,
        )

        native_json_path = private_dir / 'wt.json'
        native_json_path.write_text(json.dumps(wt_config), encoding='ascii')
        init_base = str(manifest.folder / 'basefiles') if manifest.id == 'resonance_v1' else str(common_dir)
        engine.init(init_base, str(native_json_path))
        return wt_config, engine, custom_loader

    def _build_resonance_live_loader(self, engine, session: DriverSession, market: dict, manifest: StrategyManifest):
        res_dir = str(manifest.folder)
        if res_dir not in sys.path:
            sys.path.insert(0, res_dir)
        from history.bars import HistorySource, day_number
        from native_history import EtfLiveHistoryLoader, FactorInput, factor_archive, saved_calendar

        clock = lambda: datetime.now(SHANGHAI)
        archive = factor_archive(market['storage_root'])
        days_fn, first_day = saved_calendar(market['calendar'])

        def calendar(first, last):
            return days_fn(max(first_day, first), last)

        def factor_day():
            today = clock().date()
            sessions = calendar(today - timedelta(days=30), today)
            if not sessions:
                raise ValueError('本地交易日历缺少近期交易日')
            return sessions[-1]

        factors = FactorInput(archive, manifest.instruments, day_number(factor_day()))
        loader = EtfLiveHistoryLoader(
            HistorySource(session.sdk),
            as_of=clock,
            calendar=market['calendar'],
            factors=factors,
            factor_day=factor_day,
        )
        loader._gh_factors = factors
        loader._gh_calendar = calendar
        return loader

    def _verify_resonance_baseline(self, session: DriverSession, private_dir: Path) -> None:
        res_dir = str(self.strategy_root / 'strategy_v1_wtpy')
        if res_dir not in sys.path:
            sys.path.insert(0, res_dir)
        from online_account import Account
        from online_guard import check_recovery

        db_path = private_dir / 'state.sqlite'
        plan_state = {}
        if db_path.is_file():
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                row = db.execute("SELECT payload FROM state WHERE id='plan'").fetchone()
                if row:
                    plan_state = json.loads(row[0])
        launch_shim = _SessionLaunchShim(self.driver, session, enabled=session.writable)
        acc = Account(session.sdk, launch_shim, 30)
        today_int = int(datetime.now(SHANGHAI).strftime('%Y%m%d'))
        check_recovery(private_dir, plan_state, acc.snapshot(today_int))

    def _resonance_strategy(self, manifest, member, session, private_dir, market, lot, writable,
                            heartbeat, allocation_seeds, custom_loader, stack):
        res_dir = str(manifest.folder)
        if res_dir not in sys.path:
            sys.path.insert(0, res_dir)
        from online_account import Account
        from online_guard import ExecutionGuard
        from runtime_paths import ledger_identity

        state_conn = stack.enter_context(
            closing(sqlite3.connect(private_dir / 'state.sqlite', check_same_thread=False))
        )
        state_conn.execute('CREATE TABLE IF NOT EXISTS state (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')

        class _Journal:
            def __init__(self, conn):
                self.db = conn

            def read(self, key='plan'):
                row = self.db.execute('SELECT payload FROM state WHERE id=?', (key,)).fetchone()
                return json.loads(row[0]) if row else {}

            def save(self, value, key='plan'):
                with self.db:
                    self.db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, json.dumps(value)))

        journal = _Journal(state_conn)
        ident_record = dict(
            **(ledger_identity(session.expected) if allocation_seeds else session.expected),
            recovery_id=session.recovery_id,
        )
        saved_ident = journal.read('identity')
        if saved_ident != ident_record and (
            saved_ident or journal.read() or (private_dir / 'commands.sqlite').exists()
        ):
            raise ValueError('已有 WT 状态属于其他配对、路由或账本，请使用独立运行目录')
        journal.save(ident_record, 'identity')

        # 分账时守卫只提供日历和时效，账户观测与委托统一经成员端口。
        if allocation_seeds and writable:
            account = SimpleNamespace(freshness=30)
        else:
            account = Account(session.sdk, _SessionLaunchShim(self.driver, session, enabled=writable), 30)
        clock = lambda: datetime.now(SHANGHAI)
        if custom_loader is not None:
            cal_fn = custom_loader._gh_calendar
            factor_check = custom_loader.ensure_session
        else:
            from native_history import saved_calendar

            days_fn, first_day = saved_calendar(market['calendar'])
            cal_fn = lambda first, last: days_fn(max(first_day, first), last)
            factor_check = None

        today = clock().date()
        warmup_cnt = len(cal_fn(today - timedelta(days=365), today - timedelta(days=1)))
        user = instantiate_user_strategy(
            manifest, member, lot=lot,
            extra_kwargs=dict(params=member['parameters'], guard=ExecutionGuard(account, calendar=cal_fn),
                              journal=journal, clock=clock),
        )
        user.warmup_count = warmup_cnt
        user.factor_check = factor_check
        user.heartbeat = heartbeat
        user.execution_enabled = writable
        return user

    def _mount_strategies(self, *, engine, manifests, members, session, private_dir, markets, history_days,
                          comm_rules, lot, writable, heartbeat, paper_channel, allocation_seeds,
                          custom_loader, online_bars_fn, stack):
        prepared = []
        batches = {}
        for idx, member in enumerate(members):
            spec = manifests[member['strategy']]
            market = markets[spec.id]
            member_id = allocation_seeds[idx][0] if allocation_seeds else member.get('instance_name') or spec.id
            if spec.id == 'resonance_v1':
                user = self._resonance_strategy(spec, member, session, private_dir, market, lot, writable,
                                                heartbeat, allocation_seeds, custom_loader, stack)
            else:
                extra = dict(observe_only=not writable) if spec.engine == 'hft' else None
                user = instantiate_user_strategy(spec, member, lot=lot, extra_kwargs=extra)
            port = batch = None
            if paper_channel is not None:
                if isinstance(user, HostAwareStrategy):
                    port = MemberOrderPort(
                        paper_channel, member_id, member['instruments'], lot, heartbeat.allow_write,
                        lambda: (not heartbeat.check_stop_request() and not heartbeat.stop.is_set()
                                 and not heartbeat.account_day_changed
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
        for spec, user, member_id, port, batch in prepared:
            if spec.engine == 'cta':
                days = int(history_days if history_days is not None else spec.market_data.get('warmup_days', 30))
                if not 1 <= days <= 3660:
                    raise ValueError('须指定有效的预热天数 warmup_days')

                def bars(ctx, code, period, count, cfg=markets[spec.id], warmup=days):
                    return online_bars_fn(cfg, ctx, code, period, count, warmup)

                specialized = spec.id == 'resonance_v1'
                adapter = build_managed_cta_adapter(
                    user, mode='online', observe_only=not writable, heartbeat=heartbeat,
                    allow_write_fn=heartbeat.allow_write, online_bars_fn=None if specialized else bars,
                    commodity_rules=comm_rules, default_lot=lot, custom_managed_strategy=specialized,
                    allocation=coordinators.get(batch), member_id=member_id, order_port=port,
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

    def _wire_lazy_qmt_env(
        self,
        manifest: StrategyManifest,
        explicit_deployment: str | Path | None,
        market_data_config: str | Path | None,
        stack: ExitStack,
    ) -> None:
        if os.environ.get('GUANHENG_BACKTEST_QMT_CONFIG') and os.environ.get('GUANHENG_BACKTEST_QMT_STUBS'):
            return
        if explicit_deployment is None and market_data_config is not None:
            return
        try:
            dep_path = resolve_deployment_path(
                strategy_folder=manifest.folder,
                strategy_root=self.strategy_root,
                explicit_deployment=explicit_deployment,
            )
            dep_cfg = load_deployment_config(dep_path)
            driver = QmtProxyDriver(self.repo_root)
            client_path = driver.locate(dep_path, dep_cfg, 'client')
            stubs_path = driver.locate(dep_path, dep_cfg, 'stubs')
            proxy_cfg, _ = driver._load_proxy_bundle(client_path)
        except Exception:
            return

        from tempfile import TemporaryDirectory

        tmp_dir = Path(stack.enter_context(TemporaryDirectory()))
        resolved_client = tmp_dir / 'bt-client.json'
        resolved_client.write_text(json.dumps(proxy_cfg), encoding='utf-8')
        prev_cfg = os.environ.get('GUANHENG_BACKTEST_QMT_CONFIG')
        prev_stubs = os.environ.get('GUANHENG_BACKTEST_QMT_STUBS')
        os.environ['GUANHENG_BACKTEST_QMT_CONFIG'] = str(resolved_client)
        os.environ['GUANHENG_BACKTEST_QMT_STUBS'] = str(stubs_path)

        def _restore():
            if prev_cfg is None:
                os.environ.pop('GUANHENG_BACKTEST_QMT_CONFIG', None)
            else:
                os.environ['GUANHENG_BACKTEST_QMT_CONFIG'] = prev_cfg
            if prev_stubs is None:
                os.environ.pop('GUANHENG_BACKTEST_QMT_STUBS', None)
            else:
                os.environ['GUANHENG_BACKTEST_QMT_STUBS'] = prev_stubs

        stack.callback(_restore)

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

        if mode == 'sample_csv':
            storage_csv = strategy_folder.parent / 'storage/csv'
            for code in missing:
                csv_file = storage_csv / f'{code}_{period}.csv'
                if not csv_file.is_file():
                    continue
                with csv_file.open(encoding='utf-8-sig') as handle:
                    reader = csv.DictReader(handle)
                    for row in reader:
                        raw_d = int(str(row.get('date', '0')).replace('-', ''))
                        if not (start_num <= raw_d <= end_num):
                            continue
                        raw_t = str(row.get('time', '')).replace(':', '').strip()
                        stamp = f'{raw_d:08d}{raw_t[:4].zfill(4)}' if raw_t and period != 'd1' else f'{raw_d:08d}'
                        prices = [float(row[k]) for k in ('open', 'high', 'low', 'close')]
                        trace._aggregate(trace.bars.setdefault(code, {}), stamp[:8] if trace.daily else stamp, prices)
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

        for code in missing:
            parts = code.split('.')
            if len(parts) != 3:
                continue
            exchg, _, sym = parts
            dsb_path = Path(storage_root) / 'history/his' / sub / exchg / f'{sym}.dsb'
            if not dsb_path.is_file():
                continue
            try:
                kline = helper.read_dsb_bars(str(dsb_path), isDay=(period == 'd1'))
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

        if manifest.id == 'resonance_v1':
            if start_dt is None or end_dt is None:
                raise ValueError('八 ETF 回测须提供有效的起止日期')
            return self._run_resonance_backtest(
                manifest=manifest,
                resolved=resolved,
                raw_overrides=parsed_overrides,
                start_dt=start_dt,
                end_dt=end_dt,
                explicit_deployment=deployment_path,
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
            self._wire_lazy_qmt_env(manifest, deployment_path, market_data_config, stack)
            if log_cfg_src.is_file():
                shutil.copy2(log_cfg_src, out_dir / 'logcfgbt.yaml')

            run_cwd = manifest.folder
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

            os.chdir(run_cwd)
            engine = WtBtEngine(
                EngineType.ET_CTA if manifest.engine == 'cta' else EngineType.ET_HFT,
                logCfg=str(out_dir / 'logcfgbt.yaml') if (out_dir / 'logcfgbt.yaml').is_file() else '../common/logcfgbt.yaml',
                outDir=str(out_dir),
            )
            stack.callback(engine.release_backtest)

            md_cfg_path = Path(market_data_config).resolve(strict=True) if market_data_config else None
            if md_cfg_path is None and manifest.market_data.get('mode') == 'wt_local':
                try:
                    dep_p = resolve_deployment_path(
                        strategy_folder=manifest.folder,
                        strategy_root=self.strategy_root,
                        explicit_deployment=deployment_path,
                    )
                    dep_c = load_deployment_config(dep_p)
                    _, st_root, cal_f, sess_f = QmtProxyDriver._resolve_market_and_state_paths(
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
                stack=stack,
                assets=effective_assets,
            )

            trace = ReplayTrace(out_dir, period) if record_trace else None
            if manifest.engine == 'cta':
                adapter = build_managed_cta_adapter(
                    user_stra,
                    mode='backtest',
                    commodity_rules=comm_rules,
                    default_lot=lot,
                    replay_trace=trace,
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

    def _run_resonance_backtest(
        self,
        *,
        manifest: StrategyManifest,
        resolved: dict,
        raw_overrides,
        start_dt: date,
        end_dt: date,
        explicit_deployment: str | Path | None,
        market_data_config: str | Path | None,
        record_trace: bool,
    ) -> dict:
        res_dir = str(manifest.folder)
        if res_dir not in sys.path:
            sys.path.insert(0, res_dir)
        from backtest_paths import ReplayTrace, backtest_run, check_backtest
        from market_data import cta_session_file, market_config, register_backtest_history

        if self._check_backtest_fn is not None:
            self._check_backtest_fn()
        else:
            check_backtest()

        from wtpy import EngineType, WtBtEngine
        from history.bars import day_number
        from native_history import FactorInput, factor_archive, porter_digest, saved_calendar

        shared = read_json(Path(market_data_config).resolve(strict=True)) if market_data_config else None
        if shared is None:
            try:
                dep_p = resolve_deployment_path(
                    strategy_folder=manifest.folder,
                    strategy_root=self.strategy_root,
                    explicit_deployment=explicit_deployment,
                )
                dep_c = load_deployment_config(dep_p)
                _, st_root, cal_f, sess_f = QmtProxyDriver._resolve_market_and_state_paths(
                    dep_p, dep_c, None, self.repo_root
                )
                shared = dict(
                    storage_root=str(st_root),
                    calendar_file=str(cal_f),
                    **({'session_file': str(sess_f)} if sess_f else {}),
                )
            except Exception:
                pass

        compat_manifest = dict(
            manifest.data,
            backtest=dict(
                start=start_dt.isoformat(),
                end=end_dt.isoformat(),
                market_data=manifest.market_data,
            ),
        )
        market = market_config(
            compat_manifest,
            'backtest',
            resolved,
            shared,
            shared_calendar=bool((shared or {}).get('paths', {}).get('calendar_file') or (shared or {}).get('calendar_file')),
        )

        params = resolved['parameters']
        capital = str(params['capital'])
        reserve = str(params['fee_reserve'])
        budget = float(params['budget_fraction'])
        if start_dt > end_dt or not (
            Decimal(capital).is_finite()
            and Decimal(reserve).is_finite()
            and Decimal(capital) > Decimal(reserve) >= 0
            and 0 < budget <= 0.95
        ):
            raise ValueError('日期范围、本金、预留费用或预算比例无效')
        if datetime.combine(end_dt, dt_time(15), SHANGHAI) > datetime.now(SHANGHAI):
            raise ValueError('正式回测时段尚未收盘')

        storage = market['storage_root'] / 'history'
        archive = factor_archive(market['storage_root'])
        history_days, first_day = saved_calendar(market['calendar'])
        if start_dt < first_day:
            raise ValueError('本地交易日历未覆盖回测起始日')
        warmup = max(first_day, start_dt - timedelta(days=365))
        days = history_days(warmup, end_dt)
        if not days or days != sorted(set(days)) or not warmup <= days[0] <= days[-1] <= end_dt:
            raise ValueError('交易日历为空、乱序或超出查询范围')
        expected_days = [day_number(d) for d in days if start_dt <= d]
        if not expected_days:
            raise ValueError('回测区间没有交易日')
        factors = FactorInput(archive, manifest.instruments, day_number(days[-1]))

        previous_cwd = Path.cwd()
        with backtest_run('resonance_v1') as output, ExitStack() as stack:
            stack.callback(lambda: os.chdir(previous_cwd))
            self._wire_lazy_qmt_env(manifest, explicit_deployment, market_data_config, stack)
            holidays = list(map(str, market['calendar']['calendar_weekday_closures']['SH']))
            (output / 'holidays.json').write_text(json.dumps({'CHINA': holidays}), encoding='utf-8')
            base = manifest.folder / 'basefiles'
            files = dict(
                session=str(cta_session_file(shared)),
                commodity=str(base / 'commodities.json'),
                contract=str(base / 'contracts.json'),
                holiday=str(output / 'holidays.json'),
            )
            fees_path = base / 'fees.json'
            config = dict(
                env=dict(mocker='cta'),
                replayer=dict(
                    stime=day_number(start_dt) * 10000 + 930,
                    etime=day_number(end_dt) * 10000 + 1500,
                    tick=False,
                    mode='wtp',
                    basefiles=files,
                    fees=str(fees_path),
                    store=dict(path=str(storage)),
                    path=str(storage),
                    adjfactor=factors.write(output / 'adjfactors.json'),
                ),
            )
            user_stra = instantiate_user_strategy(
                manifest,
                resolved,
                extra_kwargs=dict(
                    start=day_number(start_dt),
                    end=day_number(end_dt),
                    initial_capital_cny=capital,
                    fee_reserve_cny=reserve,
                    budget_fraction=budget,
                    sessions=[day_number(d) for d in days],
                    fees=json.loads(fees_path.read_bytes()),
                ),
            )
            trace = ReplayTrace(output, 'd1', capital=capital) if record_trace else None
            adapter = build_managed_cta_adapter(
                user_stra,
                mode='backtest',
                replay_trace=trace,
                custom_managed_strategy=True,
            )

            os.chdir(output)
            engine = WtBtEngine(
                EngineType.ET_CTA,
                logCfg=str(self.repo_root / 'dist/WtBtRunner/logcfgbt.yaml'),
                outDir=str(output),
            )
            try:
                porter_hash = porter_digest(engine)
                factors.check_porter(engine, 'backtest')
                engine.init_with_config(str(base), config)
                register_backtest_history(
                    engine,
                    market['calendar'],
                    datetime.combine(end_dt, dt_time(15), SHANGHAI),
                    stack,
                )
                engine.commitBTConfig()
                slp = resolved.get('slippage') or dict(value=0, unit='ticks')
                engine.set_cta_strategy(
                    adapter,
                    slippage=slp.get('value', 0),
                    isRatioSlp=slp.get('unit') == 'bps',
                )
                engine.run_backtest(bAsync=False)
                adapter.raise_if_failed()
                if trace is not None:
                    trace.finish()
            finally:
                engine.release_backtest()

            if hasattr(user_stra, 'check_end'):
                user_stra.check_end()
            if isinstance(raw_overrides, dict) and 'parameters' in raw_overrides:
                settings_to_save = raw_overrides
            elif raw_overrides:
                settings_to_save = dict(
                    resolved,
                    start=start_dt.isoformat(),
                    end=end_dt.isoformat(),
                    strategy_version=manifest.version,
                )
            else:
                settings_to_save = None
            if settings_to_save is not None:
                (output / 'run-settings.json').write_text(
                    json.dumps(settings_to_save, ensure_ascii=False),
                    encoding='utf-8',
                )
            if getattr(user_stra, 'days', None) != expected_days:
                raise RuntimeError('交易日回调或历史加载不完整')
            summary = user_stra.summary()
            (output / 'decisions.json').write_text(
                json.dumps(user_stra.records, ensure_ascii=False, allow_nan=False),
                encoding='utf-8',
            )
            summary.update(
                start=config['replayer']['stime'],
                end=config['replayer']['etime'],
                source='wt_local',
                porter_sha256=porter_hash,
                raw_adjustment='none',
                adjustment='front_ratio',
                history_start=day_number(days[0]),
                history_end=day_number(days[-1]),
                fees_sha256=sha256(fees_path.read_bytes()).hexdigest(),
                parameters=dict(budget_fraction=budget, fee_reserve_cny=reserve),
            )
            (output / 'result.json').write_text(
                json.dumps(summary, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
        return summary
