"""L3 可插拔通道驱动协议与首发 QmtProxyDriver 实现（QMT Proxy、Proto 与 C++ 插件零修改）。"""
from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
from time import time
from typing import Protocol

from .account_locks import AccountWriteLock
from .adapters import wt_code_to_qmt_symbol
from .process_identity import canonical_digest, read_json

IDENTITY_FIELDS = ('source_id', 'binding_id', 'active_trade_route', 'route_epoch', 'paper_ledger_generation')
# QMT OrderStatus 终态枚举：4=FILLED, 6=CANCELED, 7=REJECTED
TERMINAL_ORDER_STATUSES = frozenset({4, 6, 7})


def qmt_symbol_to_wt_hint(symbol: str) -> str:
    return symbol


def resolve_deployment_path(
    *,
    strategy_folder: Path,
    strategy_root: Path,
    explicit_deployment: str | Path | None = None,
) -> Path:
    """3 级部署配置查找：命令行 --deployment > 策略私有 online.local.json > 工作区公共 strategies/online.local.json。"""
    if explicit_deployment is not None:
        candidate = Path(explicit_deployment).expanduser().resolve(strict=True)
        if not candidate.is_file():
            raise FileNotFoundError(f'指定的部署配置文件不存在: {candidate}')
        return candidate
    resolved_folder = Path(strategy_folder).resolve()
    local_cfg = resolved_folder / 'online.local.json'
    if local_cfg.is_file():
        if local_cfg.resolve() != local_cfg:
            raise ValueError(f'策略部署配置文件不能为越界符号链接: {local_cfg}')
        return local_cfg
    shared_cfg = Path(strategy_root).resolve() / 'online.local.json'
    if shared_cfg.is_file():
        if shared_cfg.resolve() != shared_cfg:
            raise ValueError(f'公共部署配置文件不能为越界符号链接: {shared_cfg}')
        return shared_cfg
    raise FileNotFoundError(
        f'未找到在线部署配置文件（已查找 {local_cfg} 与 {shared_cfg}），请先配置 online.local.json'
    )


def require_live_automation_target(target: dict, mode: str | None) -> None:
    """柜台自动恢复必须带齐观衡核实的部署、账户和恢复目录身份。"""
    if not target.get('automation_only') or mode != 'qmt_counter':
        return
    expected = target.get('expected')
    if (target.get('execution_mode') != mode or not isinstance(target.get('deployment_digest'), str)
            or not target['deployment_digest']
            or not target.get('recovery_id') or not isinstance(expected, dict)
            or expected.get('active_trade_route') != mode or not all(k in expected for k in IDENTITY_FIELDS)):
        raise ValueError('实盘自动恢复缺少完整的部署或账户身份，已阻断启动')


def load_deployment_config_with_digest(deployment_path: Path) -> tuple[dict, str]:
    """单次读取部署文件字节，同时完成 JSON 解析、字段校验与 SHA-256 摘要计算，消除二次读取 TOCTOU。"""
    raw_bytes = Path(deployment_path).read_bytes()
    digest = sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes)
    if not isinstance(raw, dict):
        raise ValueError(f'在线部署配置格式无效: {deployment_path}')
    enabled = raw.get('enable_execution', False)
    if type(enabled) is not bool:
        raise ValueError('enable_execution 必须为布尔值')
    driver = raw.get('driver', 'qmt_proxy')
    if not isinstance(driver, str) or not driver.strip():
        raise ValueError('driver 字段无效')
    return raw, digest


def load_deployment_config(deployment_path: Path) -> dict:
    cfg, _ = load_deployment_config_with_digest(deployment_path)
    return cfg


def locate_in_deployment(deployment_path: Path, cfg: dict, key: str, repo_root: Path) -> Path:
    if key not in cfg or not isinstance(cfg[key], str) or not cfg[key].strip():
        raise ValueError(f'部署配置缺少路径字段: {key}')
    path = (deployment_path.parent / cfg[key]).resolve()
    if key in ('sdk_library', 'parser_library', 'trader_library', 'dependency_dir'):
        build_dir = repo_root / 'build'
        old_dir = build_dir / 'qmt-adapters/runtime'
        if path.is_relative_to(old_dir):
            path = build_dir / 'wt-native/runtime' / path.relative_to(old_dir)
    return path.resolve(strict=True)


@dataclass
class AccountBaseline:
    trading_day: int
    available_cash_mills: int | None
    frozen_cash_mills: int
    positions: dict[str, int]
    sellable: dict[str, int]
    working_orders: list[dict]
    frozen_positions: dict[str, int]


@dataclass
class DriverSession:
    driver_name: str
    run_id: str
    strategy_id: str
    group_id: str | None
    writable: bool
    deployment_path: Path
    deployment: dict
    state_root: Path
    storage_root: Path
    calendar_file: Path
    session_file: Path | None
    client_path: Path
    proxy_config: dict
    client_id: str
    expected: dict
    identity_digest: str
    process_generation: str
    recovery_id: str
    runtime_dir: Path
    sdk: object
    account_lock: AccountWriteLock | None = None
    trader_channel: object | None = None
    paper_channel: object | None = None
    changed: Event | None = None
    collection_enabled: bool = False


class ChannelDriver(Protocol):
    name: str
    capabilities: frozenset[str]

    def verify_and_lock(
        self,
        *,
        deployment_path: Path,
        deployment: dict,
        run_id: str,
        strategy_id: str,
        group_id: str | None,
        group_uid: str | None,
        writable: bool,
        allocation_seeds: list[list[str]] | None,
        state_root_override: Path | None,
        stack: ExitStack,
    ) -> DriverSession: ...

    def query_positions(self, session: DriverSession) -> AccountBaseline: ...

    def configure_engine(self, engine, wt_config: dict, session: DriverSession, writable: bool) -> None: ...

    def allow_write(self, session: DriverSession) -> bool: ...

    def channel_state(self, session: DriverSession) -> tuple[str, str | None]: ...

    def close_local_channel(self, session: DriverSession) -> bool: ...


class QmtProxyDriver:
    """首发 QMT 业务网关通道驱动（零 QMT Proxy / Proto / C++ 插件修改）。"""

    name = 'qmt_proxy'
    capabilities = frozenset({'quote_tick', 'history_kline', 'spot_cash', 'paper_allocation'})

    def __init__(self, repo_root: Path, *, check_native_fn=None, client_factory=None):
        self.repo_root = Path(repo_root).resolve()
        self._check_native_fn = check_native_fn
        self._client_factory = client_factory
        self._auto_stubs_dir: Path | None = None

    def _ensure_qmt_protos(self, cfg: dict | None = None, deployment_path: Path | None = None) -> None:
        from importlib.util import find_spec

        if find_spec('qmt') is not None:
            return
        if cfg and cfg.get('stubs') and deployment_path is not None:
            stubs_dir = str(self.locate(deployment_path, cfg, 'stubs'))
            if stubs_dir not in sys.path:
                sys.path.insert(0, stubs_dir)
            if find_spec('qmt') is not None:
                return
        if self._auto_stubs_dir is None:
            from tempfile import mkdtemp

            qmt_dir = str(self.repo_root / 'src/QmtAdapters')
            if qmt_dir not in sys.path:
                sys.path.insert(0, qmt_dir)
            from proxy.generate import generate

            out = Path(mkdtemp(prefix='gh-qmt-stubs-'))
            if generate(out) != 0:
                raise RuntimeError('自动编译 QMT Protobuf 协议桩失败')
            self._auto_stubs_dir = out
        if str(self._auto_stubs_dir) not in sys.path:
            sys.path.insert(0, str(self._auto_stubs_dir))

    def locate(self, deployment_path: Path, cfg: dict, key: str) -> Path:
        return locate_in_deployment(deployment_path, cfg, key, self.repo_root)

    def check_native(self, deployment_path: Path, cfg: dict) -> None:
        if self._check_native_fn is not None:
            self._check_native_fn(deployment_path, cfg)
            return
        qmt_dir = str(self.repo_root / 'src/QmtAdapters')
        if qmt_dir not in sys.path:
            sys.path.insert(0, qmt_dir)
        from native_runtime import check_strategy

        check_strategy(lambda k: self.locate(deployment_path, cfg, k))

    def _open_sdk(self, deployment_path: Path, cfg: dict, proxy_cfg: dict, private_dir: Path, stack: ExitStack):
        self._ensure_qmt_protos(cfg, deployment_path)
        if self._client_factory is not None:
            return stack.enter_context(closing(self._client_factory(proxy_cfg)))
        stubs_dir = str(self.locate(deployment_path, cfg, 'stubs'))
        if stubs_dir not in sys.path:
            sys.path.insert(0, stubs_dir)
        qmt_dir = str(self.repo_root / 'src/QmtAdapters')
        if qmt_dir not in sys.path:
            sys.path.insert(0, qmt_dir)
        from sdk.python_client import Client

        private_dir.mkdir(parents=True, exist_ok=True)
        resolved_client = private_dir / 'client.json'
        resolved_client.write_text(json.dumps(proxy_cfg), encoding='utf-8')
        return stack.enter_context(closing(Client(resolved_client)))

    @staticmethod
    def _load_proxy_bundle(client_json_path: Path) -> tuple[dict, str]:
        proxy = read_json(client_json_path)
        if not isinstance(proxy, dict):
            raise ValueError(f'客户端连接配置无效: {client_json_path}')
        resolved = dict(proxy)
        for key in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
            if not isinstance(resolved.get(key), str) or not resolved[key]:
                raise ValueError(f'客户端连接配置缺少字段 {key}')
            resolved[key] = str((client_json_path.parent / resolved[key]).resolve(strict=True))
        client_id = Path(resolved['client_id_file']).read_text(encoding='utf-8').strip()
        if not client_id:
            raise ValueError('client.id 内容为空')
        return resolved, client_id

    @staticmethod
    def _query_runtime_info(sdk, *, timeout: float | None = None) -> tuple[object, float, float]:
        from qmt.proxy.v1.reference_pb2 import RuntimeInfoRequest

        limit = getattr(sdk, 'timeout', 5.0)
        if timeout is not None:
            limit = min(limit, timeout)
        before = time()
        info = sdk.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=limit)
        after = time()
        return info, before, after

    @classmethod
    def verify_runtime_info_response(
        cls,
        info,
        before: float,
        after: float,
        cfg: dict,
        writable: bool,
    ) -> tuple[dict, str, int]:
        if (
            info.role != 'business'
            or not info.process_generation
            or not info.HasField('account')
            or info.api_version != 2
            or 'bound_commands' not in info.capabilities
        ):
            raise ValueError('无法核验账户授权或 Proxy 协议版本（需 business 网关 api_version=2 与 bound_commands）')
        server_ms = int(getattr(info, 'server_time_ms', 0) or 0)
        if server_ms <= 0:
            raise ValueError('Proxy 未返回有效的 server_time_ms，无法核验时钟偏差')
        if not (before * 1000 - 2000 <= server_ms <= after * 1000 + 2000):
            raise ValueError('策略端与 Proxy 时钟偏差超过 2 秒，请先同步系统时间')

        account = info.account
        if not info.agent_ready or not account.route_committed:
            raise ValueError('QMT Agent 或交易路由尚未确认就绪')
        if writable and not account.writes_enabled:
            raise ValueError('当前策略客户端证书未获交易写权限 writes_enabled')

        expected_route = cfg.get('trade_route')
        if expected_route not in ('local_paper', 'qmt_counter'):
            raise ValueError('部署配置 online.local.json 必须显式指定 trade_route 为 "local_paper" 或 "qmt_counter"')
        if account.active_trade_route != expected_route:
            raise ValueError(
                f'部署配置预期交易路由为 {expected_route}，但 Proxy 当前生效路由为 {account.active_trade_route}，已阻断启动'
            )

        cfg_source = cfg.get('source_id')
        cfg_binding = cfg.get('binding_id')
        if not cfg_source or not cfg_binding:
            raise ValueError('部署配置须提供 source_id 与 binding_id')
        if info.source_id != cfg_source or account.binding_id != cfg_binding:
            raise ValueError('部署配置的 source_id / binding_id 与 Proxy 实际授权账户不符')

        route_epoch = int(account.route_epoch)
        ledger_gen = str(getattr(account, 'paper_ledger_generation', '') or '')
        if route_epoch < 1 or bool(ledger_gen) != (account.active_trade_route == 'local_paper'):
            raise ValueError('Proxy 返回的交易路由代次或仿真账本代次不完整')

        expected = {
            'source_id': info.source_id,
            'binding_id': account.binding_id,
            'active_trade_route': account.active_trade_route,
            'route_epoch': route_epoch,
            'paper_ledger_generation': ledger_gen,
        }
        return expected, str(info.process_generation), server_ms

    @classmethod
    def _verify_runtime_identity(cls, sdk, cfg: dict, writable: bool) -> tuple[dict, str, int]:
        info, before, after = cls._query_runtime_info(sdk)
        return cls.verify_runtime_info_response(info, before, after, cfg, writable)

    @staticmethod
    def check_runtime_alive(session: DriverSession, *, timeout: float | None = None) -> None:
        if session.changed is not None and session.changed.is_set():
            raise ValueError('交易身份或 Proxy 进程代次已变化')
        info, _, _ = QmtProxyDriver._query_runtime_info(session.sdk, timeout=timeout)
        if info.process_generation != session.process_generation:
            if session.changed is not None:
                session.changed.set()
            raise ValueError('Proxy 进程已变化，须重启并重新核对账户')
        account = info.account
        if (
            info.role != 'business'
            or not info.HasField('account')
            or info.source_id != session.expected['source_id']
            or any(getattr(account, k) != session.expected[k] for k in IDENTITY_FIELDS[1:])
        ):
            if session.changed is not None:
                session.changed.set()
            raise ValueError('交易身份已变化，须重新确认启动')
        if not info.agent_ready or not account.route_committed or (session.writable and not account.writes_enabled):
            raise ValueError('执行权限或交易路由未确认就绪')

    @staticmethod
    def _load_shared_market_data(deployment_path: Path, cfg: dict, state_root: Path) -> dict | None:
        if isinstance(cfg.get('market_data_config'), str) and cfg['market_data_config']:
            raw_md = Path(cfg['market_data_config'])
            md_cfg_path = (
                raw_md.resolve(strict=True)
                if raw_md.is_absolute()
                else (deployment_path.parent / raw_md).resolve(strict=True)
            )
            return read_json(md_cfg_path)
        env_md = os.environ.get('GUANHENG_MARKET_DATA_CONFIG')
        if env_md and Path(env_md).is_file():
            return read_json(Path(env_md))
        candidate_shared = state_root / 'runtime/market-data.json'
        if candidate_shared.is_file():
            return read_json(candidate_shared)
        manager_db = state_root / 'guanheng-manager.sqlite3'
        if manager_db.is_file():
            try:
                with closing(sqlite3.connect(manager_db.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                    row = db.execute('SELECT version FROM settings WHERE id=1').fetchone()
                if row is not None:
                    version_md = state_root / 'config' / str(row[0]) / 'market_data.json'
                    if version_md.is_file():
                        return read_json(version_md)
            except (sqlite3.Error, OSError, ValueError):
                pass
        config_dir = state_root / 'config'
        if config_dir.is_dir():
            numeric_dirs = sorted(
                (int(p.name) for p in config_dir.iterdir() if p.is_dir() and p.name.isdigit()),
                reverse=True,
            )
            for ver in numeric_dirs:
                version_md = config_dir / str(ver) / 'market_data.json'
                if version_md.is_file():
                    return read_json(version_md)
        return None

    @staticmethod
    def _resolve_market_and_state_paths(
        deployment_path: Path,
        cfg: dict,
        state_root_override: Path | None,
        repo_root: Path,
    ) -> tuple[Path, Path, Path, Path | None, bool]:
        raw_state = state_root_override or cfg.get('state_root')
        if raw_state:
            state_root = (
                Path(raw_state).resolve()
                if Path(raw_state).is_absolute()
                else (deployment_path.parent / raw_state).resolve()
            )
        else:
            state_root = (repo_root / 'build/guanheng-manager').resolve()

        shared_market = QmtProxyDriver._load_shared_market_data(deployment_path, cfg, state_root)
        shared_paths = (shared_market or {}).get('paths') or (shared_market or {})
        # 受管模式下 Reader、Writer 和调度器必须使用同一目录、交易日历和时段。
        collection_enabled = bool(shared_paths.get('collection_enabled'))
        overrides = {} if collection_enabled else cfg
        raw_storage = overrides.get('storage_root') or shared_paths.get('storage_root')
        if not raw_storage:
            raise ValueError('部署配置须提供 storage_root（或通过 state_root 发布 market_data.json）')
        storage_root = (
            Path(raw_storage).resolve(strict=True)
            if Path(raw_storage).is_absolute()
            else (deployment_path.parent / raw_storage).resolve(strict=True)
        )

        raw_cal = overrides.get('calendar_file') or shared_paths.get('calendar_file')
        if raw_cal:
            calendar_file = (
                Path(raw_cal).resolve(strict=True)
                if Path(raw_cal).is_absolute()
                else (deployment_path.parent / raw_cal).resolve(strict=True)
            )
        else:
            default_cal = storage_root / 'calendar/calendar.json'
            if not default_cal.is_file():
                raise ValueError(f'未找到交易日历文件（已查找 {default_cal}），请配置 calendar_file')
            calendar_file = default_cal.resolve(strict=True)

        raw_session = (
            overrides.get('session_file')
            or overrides.get('cta_session_file')
            or shared_paths.get('session_file')
            or shared_paths.get('cta_session_file')
        )
        session_file = None
        if raw_session:
            session_file = (
                Path(raw_session).resolve(strict=True)
                if Path(raw_session).is_absolute()
                else (deployment_path.parent / raw_session).resolve(strict=True)
            )
        else:
            module_repo_root = Path(__file__).resolve().parents[2]
            for candidate_sess in (
                storage_root / 'sessions/cta_sessions.json',
                repo_root / 'dist/common/sessions.json',
                module_repo_root / 'dist/common/sessions.json',
                repo_root / 'strategies/wtpy_demos/common/sessions.json',
            ):
                if candidate_sess.is_file():
                    session_file = candidate_sess.resolve(strict=True)
                    break

        return state_root, storage_root, calendar_file, session_file, collection_enabled

    def verify_and_lock(
        self,
        *,
        deployment_path: Path,
        deployment: dict,
        run_id: str,
        strategy_id: str,
        group_id: str | None,
        group_uid: str | None,
        strategy_folder: Path,
        writable: bool,
        allocation_seeds: list[list[str]] | None,
        state_root_override: Path | None,
        stack: ExitStack,
        launch_target: dict | None = None,
    ) -> DriverSession:
        state_root, storage_root, calendar_file, session_file, collection_enabled = self._resolve_market_and_state_paths(
            deployment_path, deployment, state_root_override, self.repo_root
        )
        client_path = self.locate(deployment_path, deployment, 'client')
        proxy_cfg, client_id = self._load_proxy_bundle(client_path)

        # 临时用只读连接查验身份与路由，随后计算确定性的 recovery_id
        bootstrap_dir = state_root / 'runs' / run_id
        sdk = self._open_sdk(deployment_path, deployment, proxy_cfg, bootstrap_dir, stack)
        expected, process_gen, server_ms = self._verify_runtime_identity(sdk, deployment, writable)
        identity_digest = canonical_digest([1, *(expected[k] for k in IDENTITY_FIELDS)])

        from runtime_paths import check_recovery_dir, ledger_digest, recovery_id

        if allocation_seeds and not writable:
            raise ValueError('分账执行需要 enable_execution=true')
        if allocation_seeds and expected['active_trade_route'] == 'qmt_counter':
            from paper_allocation import live_fee_rules
            live_fee_rules(deployment.get('live_allocation_rules'))

        scope_digest = ledger_digest(expected) if allocation_seeds else identity_digest
        rec_id = recovery_id(scope_digest, proxy_cfg)
        if isinstance(launch_target, dict):
            # 必须在获取账户锁与核销旧命令之前复核已确认的目标身份，避免误触其他账户锁或命令库
            actual_exec_mode = expected['active_trade_route'] if writable else 'read_only'
            pinned_mode = launch_target.get('execution_mode')
            if pinned_mode and pinned_mode != 'unverified' and actual_exec_mode != pinned_mode:
                raise ValueError(f'实际执行方式 {actual_exec_mode} 与启动确认目标 {pinned_mode} 不符，已阻断启动')
            require_live_automation_target(launch_target, actual_exec_mode)
            pinned_expected = launch_target.get('expected')
            if isinstance(pinned_expected, dict):
                if expected != pinned_expected:
                    raise ValueError('实际交易账户或路由代次与启动确认目标不符，已阻断启动')
                pinned_rec = launch_target.get('recovery_id')
                if pinned_rec and rec_id != pinned_rec:
                    raise ValueError('实际恢复目录身份与启动确认目标不符，已阻断启动')
        scope_root = state_root / 'strategy-runtime'
        if group_uid:
            scope_root = scope_root / 'groups' / group_uid
        runtime_dir = (scope_root / strategy_id / rec_id).resolve()
        check_recovery_dir(strategy_folder, runtime_dir, rec_id)

        account_lock = None
        if writable:
            # 六步交接步骤 ①：获取用户级 lock.sqlite 并原子写 holder.json，核验分账库路径绑定
            account_lock = stack.enter_context(
                AccountWriteLock(
                    expected,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    group_id=group_id,
                    driver=self.name,
                )
            )
            account_lock.verify_allocation_mode(
                allocation_enabled=bool(allocation_seeds),
                state_root=state_root,
            )
            # 六步交接步骤 ②：读取旧 last-writer.json 核销上一轮未决记录，再核销本轮恢复库未决记录
            self._reconcile_previous_and_current_writers(
                sdk=sdk,
                client_id=client_id,
                expected=expected,
                process_generation=process_gen,
                proxy_server_ms=server_ms,
                account_lock=account_lock,
                current_commands_db=runtime_dir / 'commands.sqlite',
                allocation_enabled=bool(allocation_seeds),
                state_root=state_root,
            )

        return DriverSession(
            driver_name=self.name,
            run_id=run_id,
            strategy_id=strategy_id,
            group_id=group_id,
            writable=writable,
            deployment_path=deployment_path,
            deployment=deployment,
            state_root=state_root,
            storage_root=storage_root,
            calendar_file=calendar_file,
            session_file=session_file,
            collection_enabled=collection_enabled,
            client_path=client_path,
            proxy_config=proxy_cfg,
            client_id=client_id,
            expected=expected,
            identity_digest=identity_digest,
            process_generation=process_gen,
            recovery_id=rec_id,
            runtime_dir=runtime_dir,
            sdk=sdk,
            account_lock=account_lock,
            changed=Event(),
        )

    def _list_all_orders_for_reconcile(self, sdk, binding_id: str) -> None:
        from qmt.proxy.v1 import accounts_pb2 as api

        token = b''
        seen = set()
        limit = min(getattr(sdk, 'timeout', 5.0), 3.0)
        while True:
            page = sdk.accounts.ListOrders(api.AccountListRequest(binding_id=binding_id, page_token=token), timeout=limit)
            token = page.info.next_page_token
            if not token:
                return
            if token in seen:
                raise ValueError('委托分页游标重复')
            seen.add(token)

    def _reconcile_commands_sqlite(
        self,
        *,
        db_path: Path,
        recorded_client_id: str | None,
        sdk,
        current_client_id: str,
        current_expected: dict,
        current_process_generation: str = '',
        proxy_server_ms: int,
        require_exists: bool,
    ) -> None:
        if not db_path.exists():
            if require_exists:
                raise ValueError(f'上一可写运行的命令库缺失: {db_path}，请人工核实账户未决命令')
            return
        if not db_path.is_file():
            raise ValueError(f'命令库路径不是有效文件: {db_path}')

        import grpc
        self._ensure_qmt_protos()
        from qmt.proxy.v1 import orders_pb2 as orders

        with closing(sqlite3.connect(db_path, timeout=1.0, isolation_level=None)) as db:
            db.execute('PRAGMA synchronous=FULL')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'commands' not in tables:
                return
            owner_row = db.execute('SELECT client FROM owner WHERE singleton=1').fetchone() if 'owner' in tables else None
            db_client_id = (
                (owner_row[0].decode('utf-8') if isinstance(owner_row[0], bytes) else str(owner_row[0]))
                if owner_row and owner_row[0] is not None
                else recorded_client_id
            )
            pending_rows = db.execute('SELECT id, kind, body FROM commands WHERE pending=1').fetchall()
            if not pending_rows:
                return

            if not db_client_id or db_client_id != current_client_id:
                raise ValueError(
                    f'发现原客户端 {db_client_id or "未知"} 遗留 {len(pending_rows)} 笔未决命令，'
                    f'当前客户端为 {current_client_id}（GetCommand 无法跨客户端查证），请先用原客户端身份核销'
                )

            def _parse_saved(kind_text: str, raw_body: bytes):
                if kind_text not in ('place', 'cancel'):
                    raise ValueError(f'本地未决命令类型无效: {kind_text}')
                msg = orders.PlaceLimitOrderRequest() if kind_text == 'place' else orders.CancelOrderRequest()
                if not raw_body:
                    raise ValueError('本地未决命令记录内容为空')
                msg.ParseFromString(bytes(raw_body))
                exp = msg.key.expected
                saved_exp = {
                    'source_id': exp.source_id,
                    'binding_id': exp.binding_id,
                    'active_trade_route': exp.active_trade_route,
                    'route_epoch': int(exp.route_epoch),
                    'paper_ledger_generation': str(exp.paper_ledger_generation or ''),
                }
                return msg.key, int(msg.expires_at_ms), saved_exp

            def _mark_resolved(cmd_id_blob, kind_text: str, *, cancel_not_sent: bool) -> None:
                db.execute('BEGIN IMMEDIATE')
                try:
                    db.execute('UPDATE commands SET pending=0 WHERE id=?', (cmd_id_blob,))
                    if kind_text == 'cancel' and cancel_not_sent:
                        db.execute(
                            'UPDATE commands SET kind=?, business_id=id WHERE id=? AND kind=?',
                            (b'completed-cancel', cmd_id_blob, b'cancel'),
                        )
                    db.execute('COMMIT')
                except BaseException:
                    try:
                        db.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                    raise

            list_orders_triggered = False
            limit = min(getattr(sdk, 'timeout', 5.0), 3.0)

            for cmd_id_raw, kind_raw, body_raw in pending_rows:
                cmd_id_str = cmd_id_raw.decode('utf-8') if isinstance(cmd_id_raw, bytes) else str(cmd_id_raw)
                kind_str = kind_raw.decode('utf-8') if isinstance(kind_raw, bytes) else str(kind_raw)
                key_msg, expires_ms, saved_expected = _parse_saved(kind_str, body_raw)

                if key_msg.command_id != cmd_id_str:
                    raise ValueError(f'本地未决命令主键 {cmd_id_str} 与载荷 command_id {key_msg.command_id} 不一致')
                if saved_expected != current_expected:
                    raise ValueError(
                        f'未决命令 {cmd_id_str} 属于上一路由或账本代次 {saved_expected}，与当前 {current_expected} 不一致，请先人工核对账户'
                    )

                def _lookup():
                    try:
                        receipt = sdk.orders.GetCommand(key_msg, timeout=limit)
                    except grpc.RpcError as exc:
                        if exc.code() == grpc.StatusCode.NOT_FOUND:
                            return None
                        raise ValueError(f'查询未决命令 {cmd_id_str} 失败: {exc.code().name}') from exc
                    if (
                        receipt.key.binding_id != key_msg.binding_id
                        or receipt.key.command_id != key_msg.command_id
                    ):
                        raise ValueError(f'未决命令 {cmd_id_str} 收据身份不匹配')
                    return receipt

                receipt = _lookup()
                if receipt is None:
                    # 严格因果顺序：必须先确认 Proxy 观测时钟已过 expires_at_ms + 2000ms，
                    # 同时复核 Proxy role / process_generation 未变化，随后再次 GetCommand 确认仍为 NOT_FOUND。
                    info, _, _ = self._query_runtime_info(sdk, timeout=limit)
                    if getattr(info, 'role', '') != 'business' or (
                        current_process_generation and getattr(info, 'process_generation', '') != current_process_generation
                    ):
                        raise ValueError(f'核销未决命令 {cmd_id_str} 期间 Proxy 角色或进程代次发生变化，已阻断启动')
                    fresh_ms = int(getattr(info, 'server_time_ms', 0) or 0)
                    if fresh_ms <= 0:
                        raise ValueError(f'Proxy 未返回有效 server_time_ms，无法核销未决命令 {cmd_id_str}')
                    if not (expires_ms > 0 and fresh_ms >= expires_ms + 2000):
                        raise ValueError(
                            f'未决命令 {cmd_id_str} 在 Proxy 未找到且尚未过安全截止窗口（expires_at_ms={expires_ms}），已阻断启动'
                        )
                    receipt = _lookup()
                    if receipt is None:
                        _mark_resolved(cmd_id_raw, kind_str, cancel_not_sent=True)
                        continue

                if (
                    receipt.phase == orders.COMMAND_PHASE_OUTCOME_UNKNOWN
                    and not receipt.terminal_order_observed
                    and not list_orders_triggered
                ):
                    self._list_all_orders_for_reconcile(sdk, current_expected['binding_id'])
                    list_orders_triggered = True
                    receipt = _lookup()
                    if receipt is None:
                        raise ValueError(f'复核未决命令 {cmd_id_str} 时收据意外消失，请人工核对账户')

                if (
                    receipt.phase in (orders.COMMAND_PHASE_SDK_RETURNED, orders.COMMAND_PHASE_NOT_CALLED)
                    or receipt.terminal_order_observed
                ):
                    cancel_not_sent = (
                        receipt.phase == orders.COMMAND_PHASE_NOT_CALLED
                        or (
                            receipt.phase == orders.COMMAND_PHASE_SDK_RETURNED
                            and receipt.HasField('cancel_signal_sent')
                            and not receipt.cancel_signal_sent
                        )
                    )
                    _mark_resolved(cmd_id_raw, kind_str, cancel_not_sent=cancel_not_sent)
                    continue

                raise ValueError(
                    f'未决命令 {cmd_id_str} 仍处于未确定阶段 (phase={receipt.phase})，请核实柜台委托终态后再启动'
                )

    def _check_allocation_ledger_handover(
        self,
        *,
        db_path: Path,
        recorded_client_id: str | None,
        current_client_id: str,
        current_expected: dict,
        switching_to_strict: bool,
    ) -> None:
        if not db_path.is_file():
            raise ValueError(f'上一可写运行的分账账本缺失: {db_path}，禁止在未核实旧账本前启动')
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=1.0)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'plans' not in tables:
                return
            open_plans = db.execute('SELECT command FROM plans WHERE closed=0').fetchall()
            if not open_plans:
                return
            if switching_to_strict:
                raise ValueError(f'分账账本 {db_path} 仍有 {len(open_plans)} 笔未结合单计划，禁止切换到原生模式')
            if 'dispatch' in tables:
                for (cmd,) in open_plans:
                    row = db.execute('SELECT owner FROM dispatch WHERE command=?', (cmd,)).fetchone()
                    owner = row[0] if row else recorded_client_id
                    if not owner or owner != current_client_id:
                        raise ValueError(
                            f'分账未决命令 {cmd} 属于原客户端 {owner or "未知"}，当前客户端为 {current_client_id}，请先使用原客户端恢复核销'
                        )
            if 'account' in tables:
                acc = db.execute('SELECT route_epoch FROM account WHERE id=1').fetchone()
                if acc and acc[0] != current_expected['route_epoch']:
                    raise ValueError('分账存在跨路由切换的未结委托，请人工核对账本')

    def _reconcile_previous_and_current_writers(
        self,
        *,
        sdk,
        client_id: str,
        expected: dict,
        process_generation: str,
        proxy_server_ms: int,
        account_lock: AccountWriteLock,
        current_commands_db: Path,
        allocation_enabled: bool,
        state_root: Path,
    ) -> None:
        last_writer = account_lock.read_last_writer()
        if last_writer is not None:
            prev_mode = last_writer['writer_mode']
            prev_db = Path(last_writer['db_path'])
            prev_client = last_writer.get('client_id')
            if prev_mode == 'strict':
                self._reconcile_commands_sqlite(
                    db_path=prev_db,
                    recorded_client_id=prev_client,
                    sdk=sdk,
                    current_client_id=client_id,
                    current_expected=expected,
                    current_process_generation=process_generation,
                    proxy_server_ms=proxy_server_ms,
                    require_exists=True,
                )
            elif prev_mode == 'allocation':
                self._check_allocation_ledger_handover(
                    db_path=prev_db,
                    recorded_client_id=prev_client,
                    current_client_id=client_id,
                    current_expected=expected,
                    switching_to_strict=not allocation_enabled,
                )

        if not allocation_enabled and current_commands_db.exists():
            self._reconcile_commands_sqlite(
                db_path=current_commands_db,
                recorded_client_id=None,
                sdk=sdk,
                current_client_id=client_id,
                current_expected=expected,
                current_process_generation=process_generation,
                proxy_server_ms=proxy_server_ms,
                require_exists=True,
            )
        elif allocation_enabled:
            from runtime_paths import allocation_file

            cur_ledger = allocation_file(state_root, expected).resolve()
            if cur_ledger.exists():
                self._check_allocation_ledger_handover(
                    db_path=cur_ledger,
                    recorded_client_id=None,
                    current_client_id=client_id,
                    current_expected=expected,
                    switching_to_strict=False,
                )

    def query_positions(self, session: DriverSession) -> AccountBaseline:
        """读取全账户资金、未结委托与实时已成持仓（先委托后持仓并前后复核一致性，防止在途单跨 RPC 成交漏检）。"""
        from account_allocation import mills
        from qmt.proxy.v1 import accounts_pb2 as api

        binding = session.expected['binding_id']
        limit = min(getattr(session.sdk, 'timeout', 5.0), 3.0)

        def _validate_obs(obs, expected_day: int) -> None:
            if (
                not expected_day
                or int(obs.trading_day) != expected_day
                or obs.process_generation != session.process_generation
                or obs.active_trade_route != session.expected['active_trade_route']
                or any(getattr(obs, k) != session.expected[k] for k in IDENTITY_FIELDS)
                or not (-2000 <= time() * 1000 - obs.observed_at_ms <= 10000)
            ):
                raise ValueError('账户基线观测身份或时间戳与当前会话不一致')

        def _iter_pages(rpc_method, attr_name: str, expected_day: int):
            token = b''
            seen = set()
            stamp = None
            while True:
                page = rpc_method(api.AccountListRequest(binding_id=binding, page_token=token), timeout=limit)
                _validate_obs(page.info.observation, expected_day)
                if stamp is not None and stamp != page.info.observation.observed_at_ms:
                    raise ValueError('账户分页查询期间快照发生变化，请重试')
                stamp = page.info.observation.observed_at_ms
                yield from getattr(page, attr_name)
                token = page.info.next_page_token
                if not token:
                    return
                if token in seen:
                    raise ValueError('账户分页游标重复')
                seen.add(token)

        def _read_orders(expected_day: int):
            working: list[dict] = []
            fingerprint: list[tuple] = []
            for order in _iter_pages(session.sdk.accounts.ListOrders, 'orders', expected_day):
                status = int(order.status)
                row_fp = (
                    order.instrument.stock_code,
                    order.broker_order_id,
                    int(order.side),
                    int(order.quantity),
                    int(order.filled_quantity),
                    status,
                )
                fingerprint.append(row_fp)
                if status not in TERMINAL_ORDER_STATUSES:
                    working.append(
                        dict(
                            symbol=order.instrument.stock_code,
                            broker_order_id=order.broker_order_id,
                            side=int(order.side),
                            quantity=int(order.quantity),
                            filled_quantity=int(order.filled_quantity),
                            status=status,
                        )
                    )
            return working, tuple(sorted(fingerprint))

        for _attempt in range(3):
            balance = session.sdk.accounts.GetAccount(api.AccountRequest(binding_id=binding), timeout=limit)
            obs0 = balance.observation
            day = int(obs0.trading_day)
            _validate_obs(obs0, day)
            if not balance.HasField('frozen_cash'):
                raise ValueError('账户快照缺少冻结资金字段 frozen_cash')

            # 先查委托，再查持仓，随后复核一次委托指纹，消除在途单跨 RPC 成交盲区
            working_before, fp_before = _read_orders(day)

            positions: dict[str, int] = {}
            sellable: dict[str, int] = {}
            frozen_positions: dict[str, int] = {}
            for row in _iter_pages(session.sdk.accounts.ListPositions, 'positions', day):
                symbol = row.instrument.stock_code
                qty = int(row.quantity)
                if (
                    not symbol
                    or symbol in positions
                    or qty < 0
                    or not row.HasField('frozen_quantity')
                    or row.frozen_quantity < 0
                    or row.frozen_quantity > qty
                    or not row.HasField('sellable_quantity')
                    or row.sellable_quantity < 0
                    or row.sellable_quantity > qty
                ):
                    raise ValueError(f'持仓观测字段不完整或异常: {symbol}')
                if qty > 0:
                    positions[symbol] = qty
                    sellable[symbol] = int(row.sellable_quantity)
                if row.frozen_quantity > 0:
                    frozen_positions[symbol] = int(row.frozen_quantity)

            working_after, fp_after = _read_orders(day)
            if fp_before != fp_after:
                continue

            # 同时触发 ListFills 完成 Proxy 四项基线对账登记（满足 trades.py _client_reconciled 门槛）
            for _ in _iter_pages(session.sdk.accounts.ListFills, 'fills', day):
                pass

            self.check_runtime_alive(session, timeout=limit)
            return AccountBaseline(
                trading_day=day,
                available_cash_mills=mills(balance.available_cash) if balance.HasField('available_cash') else None,
                frozen_cash_mills=mills(balance.frozen_cash),
                positions=positions,
                sellable=sellable,
                working_orders=working_after,
                frozen_positions=frozen_positions,
            )

        raise ValueError('账户基线对账期间检测到委托状态连续变化，请稍后重试启动')

    @staticmethod
    def verify_strict_baseline(
        *,
        baseline: AccountBaseline,
        generated_dir: Path,
        member_names: list[str],
        engine: str = 'cta',
    ) -> None:
        """执行首版 strict 准入规则：全账户零在挂委托/零冻结资金 + 实际持仓与 generated/ 保存目标严格一致（HFT 须空仓过夜）。"""
        if baseline.working_orders or baseline.frozen_positions or baseline.frozen_cash_mills > 0:
            details = ', '.join(
                f"{item['symbol']}(单号={item['broker_order_id'] or '未知'}, 已成={item['filled_quantity']}/{item['quantity']})"
                for item in baseline.working_orders[:8]
            )
            if not details and baseline.frozen_positions:
                details = ', '.join(f'{sym}(冻结={qty})' for sym, qty in sorted(baseline.frozen_positions.items()))
            if not details and baseline.frozen_cash_mills > 0:
                details = f'冻结资金={baseline.frozen_cash_mills / 1000:.3f}'
            raise ValueError(f'首版严格模式要求启动时全账户零未结在挂委托与零异常冻结，当前存在: {details}')

        actual_holdings = {sym: qty for sym, qty in baseline.positions.items() if qty != 0}
        if engine == 'hft':
            if actual_holdings:
                detail = '；'.join(f'{sym}: {qty}' for sym, qty in sorted(actual_holdings.items()))
                raise ValueError(f'首版可写 HFT 策略须日内平仓、空仓过夜，检测到账户持仓: {detail}')
            return

        expected_holdings: dict[str, int] = {}
        portfolio_path = generated_dir / 'portfolio/datas.json'
        stradata_dir = generated_dir / 'stradata'

        allowed_members = set(member_names)
        if stradata_dir.is_dir():
            stray_files = sorted(p.name for p in stradata_dir.glob('*.json') if p.stem not in allowed_members)
            if stray_files:
                raise ValueError(
                    f'恢复目录存在未在当前策略组登记的历史成员状态文件 {", ".join(stray_files)}，请先核查或归档后再启动'
                )

        member_totals: dict[str, int] = {}
        for name in member_names:
            s_path = stradata_dir / f'{name}.json'
            if not s_path.is_file():
                continue
            doc = read_json(s_path) or {}
            if doc.get('signals'):
                raise ValueError(f'恢复目录 {s_path.name} 存在尚未执行的待触发信号，请核对后再启动')
            for pos in doc.get('positions', ()):
                vol = pos.get('volume', 0)
                if vol:
                    rounded = int(round(float(vol)))
                    if abs(float(vol) - rounded) > 1e-6 or rounded < 0:
                        raise ValueError(f'恢复目录 {s_path.name} 记录了异常持仓数量: {pos}')
                    sym = wt_code_to_qmt_symbol(str(pos['code']))
                    member_totals[sym] = member_totals.get(sym, 0) + rounded

        if portfolio_path.is_file():
            p_doc = read_json(portfolio_path) or {}
            if p_doc.get('signals'):
                raise ValueError('组合恢复文件 portfolio/datas.json 存在尚未执行的待触发信号，请核对后再启动')
            for pos in p_doc.get('positions', ()):
                vol = pos.get('volume', 0)
                if vol:
                    rounded = int(round(float(vol)))
                    if abs(float(vol) - rounded) > 1e-6 or rounded < 0:
                        raise ValueError(f'组合恢复文件 datas.json 记录了异常持仓数量: {pos}')
                    sym = wt_code_to_qmt_symbol(str(pos['code']))
                    expected_holdings[sym] = expected_holdings.get(sym, 0) + rounded
            if expected_holdings != member_totals:
                raise ValueError(
                    f'WT 组合恢复文件持仓 {expected_holdings} 与成员恢复文件汇总 {member_totals} 不一致，请先核查恢复目录'
                )
        else:
            expected_holdings = member_totals

        if actual_holdings != expected_holdings:
            all_syms = sorted(set(actual_holdings) | set(expected_holdings))
            diffs = [
                f'{sym}: 恢复目录预期 {expected_holdings.get(sym, 0)} vs 账户实际 {actual_holdings.get(sym, 0)}'
                for sym in all_syms
                if actual_holdings.get(sym, 0) != expected_holdings.get(sym, 0)
            ]
            raise ValueError('账户实际持仓与当前策略/策略组恢复基线不一致，已阻断启动: ' + '；'.join(diffs))

    def trader_config_dict(self, session: DriverSession) -> dict:
        return dict(
            proxy=session.proxy_config,
            binding_id=session.expected['binding_id'],
            expected=session.expected,
            run_id=session.run_id,
            process_generation=session.process_generation,
            state_db=str((session.runtime_dir / 'commands.sqlite').resolve()),
            writes_enabled=session.writable,
        )

    def configure_engine(
        self,
        engine,
        wt_config: dict,
        session: DriverSession,
        writable: bool,
        *,
        use_paper_channel: bool = False,
        calendar: dict | None = None,
    ) -> None:
        wt_config['parsers'] = [
            dict(active=True, id='qmt', module='ParserQmtProxy', proxy=session.proxy_config)
        ]
        if use_paper_channel:
            wt_config['traders'] = []
            wt_config['executers'] = []
        else:
            trader_entry = {
                'active': True,
                'id': 'qmt',
                'module': 'TraderQmtProxy',
                **self.trader_config_dict(session),
                'writes_enabled': bool(writable),
            }
            wt_config['traders'] = [trader_entry]

        if calendar is not None:
            qmt_dir = str(self.repo_root / 'src/QmtAdapters')
            if qmt_dir not in sys.path:
                sys.path.insert(0, qmt_dir)
            from history.wtpy_loader import prepare_live_history

            runtime_lib_dir = self.locate(session.deployment_path, session.deployment, 'parser_library').parent
            prepare_live_history(engine, wt_config, calendar, runtime_lib_dir)

    def allow_write(self, session: DriverSession, *, stop_requested: bool = False) -> bool:
        if stop_requested or not session.writable:
            return False
        if session.changed is not None and session.changed.is_set():
            return False
        channel = session.paper_channel or session.trader_channel
        if channel is None or channel.state() <= 0:
            return False
        try:
            self.check_runtime_alive(session, timeout=1.5)
        except Exception:
            return False
        return (
            not stop_requested
            and (session.changed is None or not session.changed.is_set())
            and channel.state() > 0
        )

    def channel_state(self, session: DriverSession) -> tuple[str, str | None]:
        if session.changed is not None and session.changed.is_set():
            return 'identity_changed', None
        channel = session.paper_channel or session.trader_channel
        if channel is None:
            return 'unverified', None
        day = channel.state()
        if day == -3:
            return 'lost', 'trading_day_changed'
        if day < 0:
            return 'lost', None
        status = getattr(channel, 'trade_status', None)
        if isinstance(status, tuple) and len(status) == 2:
            return status
        return ('ready', None) if day > 0 else ('unverified', None)

    def close_local_channel(self, session: DriverSession) -> bool:
        channel = session.paper_channel or session.trader_channel
        if channel is None:
            return True
        return bool(channel.drain())
