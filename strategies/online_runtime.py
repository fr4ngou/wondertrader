"""策略进程核验受管运行描述、交易通道与 WT 恢复状态，并发布本次运行证据。"""
import ctypes
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import sleep
import traceback

from attribution import changed_days, publish
from runtime_paths import check_recovery_dir, ledger_digest, recovery_id

FIELDS = ('source_id', 'binding_id', 'active_trade_route', 'route_epoch', 'paper_ledger_generation')


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                             separators=(',', ':')).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def cta_filters(directory):
    # WT 与 WtMonSvr 约定从组合工作目录读取同名文件。保留既有 YAML。
    directory = Path(directory)
    path = directory/'filters.json'
    if not path.exists() and (directory/'filters.yaml').exists():
        path = directory/'filters.yaml'
    if path.resolve() != path:
        raise ValueError('过滤器路径无效')
    if path.suffix == '.json' and path.exists() and not isinstance(json.loads(path.read_bytes()), dict):
        raise ValueError('过滤器配置无效')
    return path.name


class IdentityChanged(ValueError):
    pass


def _process_record(run_id):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'apps/guanheng'))
    try:
        from guanheng_app.process_evidence import identity
    finally:
        sys.path.pop(0)
    pid = os.getpid()
    return dict(run_id=run_id, pid=pid, process_created=identity(pid)['created'])


class Launch:
    def __init__(self, folder, deployment, settings, entry):
        self.run_id = settings.get('run_id')
        if not isinstance(self.run_id, str) or not re.fullmatch('[0-9a-f]{32}', self.run_id):
            raise ValueError('在线运行须通过管理器预检并确认启动')
        self.root = Path(settings['runs_root']).resolve(strict=True)
        ref = f'{self.run_id}/expected.json'
        path = self.root/ref
        if settings['descriptor_ref'] != ref or path.resolve(strict=True) != path:
            raise ValueError('运行描述路径无效')
        data = path.read_bytes()
        if sha256(data).hexdigest() != settings['descriptor_digest']:
            raise ValueError('运行描述摘要不符')
        expected = json.loads(data)
        if expected.get('run_id') != self.run_id:
            raise ValueError('启动编号与运行描述不符')
        # 在加载 DLL、连接柜台之前留下独立证据。相同运行编号不能接管其他进程。
        record = _process_record(self.run_id)
        marker = path.with_name('process.json')
        try:
            with marker.open('x', encoding='utf8') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if json.loads(marker.read_bytes()) != record:
                raise ValueError('运行编号已被其他进程使用')
        values = {key: settings[key] for key in ('strategy', 'entry', 'instruments', 'benchmarks', 'parameters')}
        self.group_id = expected.get('group_id')
        if 'portfolio_id' in settings:
            if settings['portfolio_id'] != expected['group_id']:
                raise ValueError('预检与组合不符')
            values.update({k: settings[k] for k in ('portfolio_id', 'portfolio_name', 'portfolio_uid', 'members', 'group_revision')})
        if (expected['strategy_id'] != values['strategy'] or digest(values) != settings['parameters_digest']
                or any(expected[k] != settings[k] for k in
                       ('run_id', 'strategy_version', 'config_version', 'parameters_digest'))):
            raise ValueError('预检与实际运行版本或参数不符')
        if (folder/values['entry']).resolve(strict=True) != entry:
            raise ValueError('预检与实际入口不符')
        if deployment != folder/'online.local.json':
            raise ValueError('请使用受管策略的本机部署文件')
        manifest = (folder/'strategy.json').read_bytes()
        raw = deployment.read_bytes()
        if (sha256(raw).hexdigest() != expected['deployment_digest']
                or sha256(manifest).hexdigest() != expected['manifest_digest']
                or sha256(entry.read_bytes()).hexdigest() != expected['entry_digest']):
            raise ValueError('策略部署、清单或入口已变化，请重新预览')
        self.allocation = expected.get("allocation")
        self.inventory = expected.get("inventory")
        self.opening_baseline = expected.get("opening_baseline")
        rows = [values, *values.get("members", [])]
        requested = None
        scope = values.get("portfolio_uid") or expected.get("group_id")
        if values["strategy"] == "dual_thrust_etf" and any(r["parameters"].get("initial_cash") for r in rows):
            requested = [[scope + "/" + row.get("instance_name", values["strategy"]),
                          str(row["parameters"]["initial_cash"])] for row in rows]
        elif values["strategy"] == "resonance_v1" and values["parameters"].get("use_allocation"):
            requested = [[scope + "/resonance_v1", str(values["parameters"]["capital"])]]
        if self.allocation and (not self.inventory or any(
                row["instruments"] != self.inventory["instruments"] for row in rows)):
            raise ValueError("持仓接管范围与实际成员不符")
        if (self.allocation != requested or self.allocation and
                (expected["active_trade_route"] != "local_paper" or expected["enable_execution"] is not True)):
            raise ValueError("分账成员或仿真路由与预检不符")
        self.manifest = json.loads(manifest)
        self.cfg = json.loads(raw)
        self.client = (folder/self.cfg['client']).resolve(strict=True)
        self.enabled = self.cfg.get('enable_execution', False)
        self.expected = {key: expected[key] for key in FIELDS}
        self.identity_digest = digest([1, *self.expected.values()])
        if (self.manifest['id'] != values['strategy'] or type(self.enabled) is not bool
                or self.enabled is not expected['enable_execution']
                or self.client != Path(expected['client_config']).resolve(strict=True)
                or self.identity_digest != expected['identity_digest']
                or self.cfg['binding_id'] != expected['binding_id']
                or self.cfg.get('source_id', expected['source_id']) != expected['source_id']
                or not expected['binding_id'] or not expected['source_id']
                or type(expected['route_epoch']) is not int or expected['route_epoch'] < 1
                or expected['active_trade_route'] not in ('local_paper', 'qmt_counter')
                or bool(expected['paper_ledger_generation']) != (expected['active_trade_route'] == 'local_paper')):
            raise ValueError('策略身份、账户连接或执行开关与预检不符')
        self.shared = json.loads(Path(expected['market_data_config']).read_bytes())
        if self.shared['version'] != expected['config_version']:
            raise ValueError('行情配置版本已变化')
        self.proxy = json.loads(self.client.read_bytes())
        for key in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
            self.proxy[key] = str((self.client.parent/self.proxy[key]).resolve(strict=True))
        scope = ledger_digest(self.expected) if self.allocation else self.identity_digest
        self.recovery_id = recovery_id(scope, self.proxy)
        self.runtime_dir = Path(expected['runtime_dir'])
        if (self.runtime_dir.parent.name != values['strategy']
                or settings.get('runtime_dir', expected['runtime_dir']) != expected['runtime_dir']):
            raise ValueError('恢复目录与策略不符')
        self.folder = folder
        check_recovery_dir(folder, self.runtime_dir, self.recovery_id)
        self.generation = expected['process_generation']
        if not isinstance(self.generation, str) or not self.generation:
            raise ValueError('缺少预检确认的 Proxy 进程代次')
        self.changed = Event()

    def locate(self, key):
        path = (self.folder / self.cfg[key]).resolve()
        # 仅迁移本仓库过去的默认目录。保留用户指定的其他位置和预检过的原始部署文件。
        if key in ('sdk_library', 'parser_library', 'trader_library', 'dependency_dir'):
            build = Path(__file__).resolve().parents[1] / 'build'
            old = build / 'qmt-adapters/runtime'
            if path.is_relative_to(old):
                path = build / 'wt-native/runtime' / path.relative_to(old)
        return path.resolve(strict=True)

    def check_native(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/QmtAdapters'))
        from native_runtime import check_strategy
        check_strategy(self.locate)

    def invalidate(self, message):
        self.changed.set()
        raise IdentityChanged(message)

    def check(self, sdk, *, timeout=None):
        from qmt.proxy.v1.reference_pb2 import RuntimeInfoRequest
        deadline = sdk.timeout if timeout is None else min(sdk.timeout, timeout)
        info = sdk.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=deadline)
        if self.changed.is_set() or info.process_generation != self.generation:
            self.invalidate('Proxy 进程已变化，须重启并重新核对账户')
        account = info.account
        if (info.role != 'business' or not info.process_generation or not info.HasField('account')
                or info.api_version != 2 or 'bound_commands' not in info.capabilities):
            raise ValueError('无法核验账户授权或 Proxy 协议版本')
        if (info.source_id != self.expected['source_id']
                or any(getattr(account, k) != self.expected[k] for k in FIELDS[1:])):
            self.invalidate('交易身份已变化，须重新确认启动')
        if not info.agent_ready or not account.route_committed or self.enabled and not account.writes_enabled:
            raise ValueError('执行权限或交易路由未确认就绪')
        return info.process_generation

    def claim_account(self, stack):
        if not self.enabled:
            return
        raise ValueError('旧版在线启动入口已停止支持可写执行，请改用 python -m strategies.host run')

    def bind_generated(self):
        check_recovery_dir(self.folder, self.runtime_dir, self.recovery_id)
        generated = self.runtime_dir/'generated'
        generated.mkdir(parents=True, exist_ok=True)
        marker = generated/'qmt-identity'
        if not marker.exists():
            with marker.open('x', encoding='ascii') as stream:
                stream.write(self.recovery_id)
        return generated

    def trader(self):
        return dict(proxy=self.proxy, binding_id=self.expected['binding_id'], expected=self.expected,
                    run_id=self.run_id, process_generation=self.generation,
                    state_db=str(self.runtime_dir/'commands.sqlite'), writes_enabled=self.enabled)


class TraderChannel:
    """与 WT 加载相同路径的交易插件。只有本次运行的已追平通道返回正交易日。"""

    def __init__(self, library, run_id):
        self.dll = ctypes.CDLL(str(library.resolve(strict=True)))
        self.run_id = run_id.encode('ascii')
        for method in (self.dll.qmtChannelState, self.dll.qmtStopTrader):
            method.argtypes = [ctypes.c_char_p]
            method.restype = ctypes.c_int

    def state(self):
        return self.dll.qmtChannelState(self.run_id)

    def drain(self):
        return self.dll.qmtStopTrader(self.run_id) == 1


def exit_host(code):
    # WT 没有停止异步调度、Parser 与回调的接口。不要在它们运行时析构
    # Python 或触发 Windows DLL_PROCESS_DETACH 中的 C++ 静态对象析构。
    if os.name == 'nt':
        terminate = ctypes.WinDLL('kernel32').TerminateProcess
        terminate.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        terminate.restype = ctypes.c_int
        terminate(-1, code)  # GetCurrentProcess() 伪句柄
    os._exit(code)


class Heartbeat:
    def __init__(self, launch, state_db, interval=5, *, keep_market_on_day_change=False):
        self.launch, self.db, self.interval = launch, state_db, interval
        self.target = launch.root/launch.run_id/'status.json'
        self.stop = Event()
        self.callback_lock = Lock()
        self.stop_operation_id = None
        self.channel = self.sdk = None
        self.native_started = self.drained = False
        self.channel_failed = False
        self.keep_market_on_day_change = keep_market_on_day_change
        self.account_day_changed = False
        self.cursor = 0
        self.lock = Lock()
        self.thread = Thread(target=self._loop, name='strategy-heartbeat', daemon=True)
        self.exporter = Thread(target=self._export_loop, name='strategy-attribution', daemon=True)
        self.report = dict(**_process_record(launch.run_id),
                           sequence=0, runtime_state='starting', initialization='pending', market='waiting',
                           decision='waiting', trade_channel='unverified', attribution_sequence=0,
                           execution_mode=launch.expected['active_trade_route'] if launch.enabled else 'read_only')

    def update(self, **fields):
        with self.lock:
            self.report.update(fields)

    def market(self):
        self.update(market='received', last_market_at=now())

    def decision(self, state='evaluated'):
        self.update(decision=state, last_decision_at=now())

    def _request(self):
        try:
            request = json.loads(self.target.with_name('stop-request.json').read_bytes())
        except (OSError, ValueError):
            return
        if (isinstance(request, dict) and request.get('run_id') == self.launch.run_id
                and isinstance(request.get('operation_id'), str) and request['operation_id']):
            self.stop_operation_id = request['operation_id']
            self.stop.set()

    def _channel_ready(self):
        day = self.channel.state()
        if day == -3 and self.keep_market_on_day_change:
            self.account_day_changed = True
            return False
        if day < 0 and not self.stop.is_set():
            self.channel_failed = True
            self.stop.set()
        return day > 0 and not self.account_day_changed

    def callback(self, fn, *args):
        if self.callback_lock.acquire(blocking=False):
            try:
                if not self.stop.is_set():
                    fn(*args)
            finally:
                self.callback_lock.release()

    def allow_write(self):
        # 计算中可能有耗时行情或账户查询，必须在写本地目标之前再次核验。
        self._request()
        if self.stop.is_set() or not self.launch.enabled or not self._channel_ready():
            return False
        try:
            self.launch.check(self.sdk)
        except Exception:
            self.update(trade_channel='unverified', trade_channel_reason=None)
            return False
        self._request()
        return not self.stop.is_set() and not self.launch.changed.is_set() and self._channel_ready()

    def _write(self):
        with self.lock:
            self.report['sequence'] += 1
            self.report['heartbeat_at'] = now()
            payload = json.dumps(self.report).encode()
        with NamedTemporaryFile(dir=self.target.parent, delete=False) as stream:
            stream.write(payload)
            if self.stop.is_set():
                stream.flush()
                os.fsync(stream.fileno())
        try:
            os.replace(stream.name, self.target)
        finally:
            Path(stream.name).unlink(missing_ok=True)

    def _publish(self):
        if not self.db.is_file():
            return
        try:
            days = changed_days(self.db, self.cursor)
        except Exception as exc:
            print('本次归属扫描失败', type(exc).__name__, flush=True)
            return
        # 新增关联须重读整日。没有新增关联的失败日期只重试未完成的运行。
        pending = getattr(self, '_attribution_retry', {})
        pending.update((day, None) for day, _ in days)
        if not pending:
            return
        retry = {}
        for day, runs in pending.items():
            failed = set()
            try:
                publish(self.db, self.launch.root, self.launch.identity_digest, day,
                        only_runs=runs, failed_runs=failed)
            except Exception as exc:
                print('归属交易日待重试', day, type(exc).__name__, flush=True)
                retry[day] = runs
                continue
            if failed:
                retry[day] = failed
                if runs != failed:
                    print('归属运行待重试', day, len(failed), flush=True)
        self._attribution_retry = retry
        # 扫描游标与全部导出完成的序号分开。进程重启时从零扫描，补回未完成的运行。
        if days:
            self.cursor = max(cursor for _, cursor in days)
        if retry:
            self.update(attribution_pending_days=len(retry))
        else:
            self.update(attribution_pending_days=0, attribution_sequence=self.cursor)

    def _loop(self):
        while not self.stop.wait(self.interval):
            if self.sdk is not None:
                try:
                    self.launch.check(self.sdk, timeout=1)
                    ready = not self.stop.is_set() and self._channel_ready()
                    status = getattr(self.channel, 'trade_status', None)
                    state, reason = (status if isinstance(status, tuple) and len(status) == 2
                                     else ('ready' if ready else 'unverified', None))
                except Exception:
                    state, reason = 'unverified', None
                if self.account_day_changed:
                    state, reason = 'lost', 'trading_day_changed'
                if self.launch.changed.is_set():
                    state, reason = 'identity_changed', None
                self.update(trade_channel=state, trade_channel_reason=reason)
            if self.stop.is_set():
                return
            try:
                self._write()
            except OSError as exc:
                print('本次心跳发布失败', type(exc).__name__, flush=True)

    def _export_loop(self):
        while not self.stop.wait(self.interval):
            self._publish()

    def __enter__(self):
        self._write()
        self.thread.start()
        self.exporter.start()
        return self

    def __exit__(self, kind, *_):
        self.stop.set()
        # 先封闭新决策，等待正在执行的策略回调，然后在插件属主线程排空回报。
        with self.callback_lock:
            self.drained = not self.native_started or self.channel.drain()
        self.thread.join()
        self.exporter.join()
        self._publish()
        failure = bool(kind) or not self.drained or self.launch.changed.is_set() or self.channel_failed
        self.update(runtime_state='failed' if failure else 'stopping',
                    trade_channel='identity_changed' if self.launch.changed.is_set() else 'lost',
                    trade_channel_reason=None)
        self._write()

    def exit_after_cleanup(self, kind, error, tb):
        """注册在 ExitStack 最外层，等待 SQLite、SDK 和实例锁完成清理。"""
        if not self.native_started and not self.stop_operation_id:
            return
        failed = kind is not None or self.report['runtime_state'] == 'failed'
        try:
            if kind:
                traceback.print_exception(kind, error, tb)
            if self.stop_operation_id and not failed:
                self.update(stop_ready=True, stop_operation_id=self.stop_operation_id)
                self._write()
                if self.native_started:
                    sleep(2)  # WatchDog 失联时自行退出。
        finally:
            if self.native_started:
                exit_host(int(failed))

    def run(self, sdk, engine, library, before_run=None, *, channel=None):
        self._request()
        if self.stop.is_set():
            return
        self.launch.check(sdk)
        self.channel = channel if channel is not None else TraderChannel(library, self.launch.run_id)
        self.native_started = True  # commitConfig 已可能创建 Trader 的读线程。
        engine.commitConfig()
        if self.channel.state() < 0:
            raise RuntimeError('未加载本次运行的交易插件')
        self._request()
        if self.stop.is_set():
            return
        if before_run:
            before_run()
        self.launch.check(sdk)
        self._request()
        if self.stop.is_set():
            return
        self.sdk = sdk
        engine.run(True)
        self.update(runtime_state='running')
        while not self.stop.wait(.1):
            self._request()
            if self.launch.changed.is_set():
                self.stop.set()
            self._channel_ready()
