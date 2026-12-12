"""策略进程核验受管运行描述、交易通道与 WT 恢复状态，并发布本次运行证据。"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread

from attribution import publish

FIELDS = ('source_id', 'binding_id', 'active_trade_route', 'route_epoch', 'paper_ledger_generation')
SHANGHAI = timezone(timedelta(hours=8))


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                             separators=(',', ':')).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


class IdentityChanged(ValueError):
    pass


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
        values = {key: settings[key] for key in ('strategy', 'entry', 'instruments', 'benchmarks', 'parameters')}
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
        self.recovery_id = digest([self.identity_digest, *(
            sha256(Path(self.proxy[k]).read_bytes()).hexdigest() for k in ('ca_file', 'client_id_file'))])

    def check(self, sdk):
        from qmt.proxy.v1.reference_pb2 import RuntimeInfoRequest
        info = sdk.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=sdk.timeout)
        account = info.account
        if (info.role != 'business' or not info.process_generation or not info.HasField('account')
                or info.api_version != 2 or 'bound_commands' not in info.capabilities):
            raise ValueError('无法核验账户授权或 Proxy 协议版本')
        if (info.source_id != self.expected['source_id']
                or any(getattr(account, k) != self.expected[k] for k in FIELDS[1:])):
            raise IdentityChanged('交易身份已变化，须重新确认启动')
        if not info.agent_ready or not account.route_committed or self.enabled and not account.writes_enabled:
            raise ValueError('执行权限或交易路由未确认就绪')
        return info.process_generation

    def bind_generated(self, folder):
        generated = folder/'generated'
        generated.mkdir(exist_ok=True)
        marker = generated/'qmt-identity'
        if marker.exists():
            if marker.read_text(encoding='ascii') != self.recovery_id:
                raise ValueError('WT 恢复目录属于其他配对、路由或账本，请先归档')
        elif any(generated.iterdir()):
            raise ValueError('WT 恢复目录缺少身份记录，请先归档')
        else:
            with marker.open('x', encoding='ascii') as stream:
                stream.write(self.recovery_id)
        return generated

    def trader(self, private):
        return dict(proxy=self.proxy, binding_id=self.expected['binding_id'], expected=self.expected,
                    run_id=self.run_id, state_db=str(private/'commands.sqlite'), writes_enabled=self.enabled)


class Heartbeat:
    def __init__(self, launch, state_db, interval=5):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'apps/guanheng'))
        try:
            from guanheng_app.process_evidence import identity
        finally:
            sys.path.pop(0)
        self.launch, self.db, self.interval = launch, state_db, interval
        self.target = launch.root/launch.run_id/'status.json'
        self.stop = Event()
        self.lock = Lock()
        self.thread = Thread(target=self._loop, name='strategy-heartbeat', daemon=True)
        self.exporter = Thread(target=self._export_loop, name='strategy-attribution', daemon=True)
        self.report = dict(run_id=launch.run_id, pid=os.getpid(), process_created=identity(os.getpid())['created'],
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

    def _write(self):
        with self.lock:
            self.report['sequence'] += 1
            self.report['heartbeat_at'] = now()
            payload = json.dumps(self.report).encode()
        with NamedTemporaryFile(dir=self.target.parent, delete=False) as stream:
            stream.write(payload)
        try:
            os.replace(stream.name, self.target)
        finally:
            Path(stream.name).unlink(missing_ok=True)

    def _publish(self):
        if self.db.is_file():
            try:
                day = datetime.now(SHANGHAI).strftime('%Y%m%d')
                count = publish(self.db, self.launch.root, self.launch.identity_digest, day)
                self.update(attribution_sequence=count)
            except Exception as exc:
                print('本次归属导出失败', type(exc).__name__, flush=True)

    def _loop(self):
        while not self.stop.wait(self.interval):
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
        self.thread.join()
        self.exporter.join()
        self._publish()
        self.update(runtime_state='failed' if kind and kind is not SystemExit else 'stopping')
        self._write()

    def run(self, sdk, engine):
        generation = self.launch.check(sdk)
        engine.run(True)
        self.update(runtime_state='running')
        # Trader 独立执行写前核验与基线对账。运行查询仅能确认授权与身份。
        while not self.stop.wait(self.interval):
            try:
                current = self.launch.check(sdk)
            except IdentityChanged:
                self.update(trade_channel='identity_changed')
                raise
            except Exception:
                self.update(trade_channel='unverified')
                continue
            if current != generation:
                self.update(trade_channel='unverified')
                generation = current
