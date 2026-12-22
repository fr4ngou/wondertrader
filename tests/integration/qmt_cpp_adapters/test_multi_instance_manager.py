"""Local mock end-to-end verification for multi-instance Web/Tray QMT Proxy Manager."""
from concurrent import futures
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http import cookies
import ast
import json
import os
from pathlib import Path
import queue
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

import grpc
import pytest

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / 'src/QmtAdapters'
sys.path[:0] = [str(ADAPTER), str(ROOT / 'connectors/qmt_shm/agent'), str(ROOT / 'connectors/qmt_shm/host'), str(ROOT / 'apps/guanheng')]

from proxy.generate import generate

_sdk_tmp = TemporaryDirectory()
assert generate(Path(_sdk_tmp.name)) == 0
sys.path.insert(0, _sdk_tmp.name)

from guanheng_qmt_shm_agent.trading_contract import command_digest
from manager.desktop import Manager
from manager.service import ApiError, ManagerController, ManagerHttpServer
from manager.setup import Instances
from proxy import identity, paper_config, trade_route
from proxy.market import DEFAULTS as MARKET_DEFAULTS, MarketServices
from proxy.server import create_server
from proxy.services import Services
from proxy.trades import TradeServices
from shm.channel import SourceError

DAY = 20261221
STAMP = int(datetime(2026, 12, 21, 10, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)


def _mock_sdk_collector(output_path: Path, qmt_dir: Path, sdk_python):
    import hashlib
    stdlib_dir = Path(json.__file__).resolve().parent.parent
    exe = qmt_dir / 'bin.x64/pythonw.exe'
    dll = qmt_dir / 'bin.x64/python36.dll'
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b'mock-pythonw')
    dll.write_bytes(b'mock-python36-dll')
    payload = {
        'schema_version': 'qmt.memory-sdk.v1',
        'python_version': [3, 6, 8],
        'python_executable': str(sdk_python or exe),
        'python_sha256': hashlib.sha256(exe.read_bytes()).hexdigest(),
        'python_dll_sha256': hashlib.sha256(dll.read_bytes()).hexdigest(),
        'builtin_names': sorted(sys.builtin_module_names),
        'stdlib_root': str(stdlib_dir),
    }
    output_path.write_text(json.dumps(payload), encoding='utf-8')


def _mock_pair_creator(*, pair: Path, sdk_path: Path, license_file: Path,
                       profile_dict: dict, listen: str, server_name: str, port: int):
    import secrets
    from proxy.identity import address, credentials, new_file
    from proxy.manifest import build_manifest

    pair.mkdir(parents=True, exist_ok=True)
    rid = str(uuid.uuid4())
    client_id = str(uuid.uuid4())
    endpoint = address(server_name, port)
    listen_addr = address(listen, port)

    def write(name, payload):
        new_file(pair / name, payload)

    def save(name, obj):
        write(name, json.dumps(obj, indent=2).encode('utf-8'))

    fp = credentials(write, client_id, server_name)
    client = {
        'endpoint': endpoint,
        'ca_file': str(pair / 'ca.pem'),
        'cert_file': str(pair / 'client.pem'),
        'key_file': str(pair / 'client.key'),
        'timeout_ms': 60000,
        'client_id_file': str(pair / 'client.id'),
    }
    write('client.id', client_id.encode('utf-8'))
    write('strategy.py', f'# mock strategy route={rid}\n'.encode('utf-8'))
    write('CPYTHON-LICENSE.txt', license_file.read_bytes())
    save('client.json', client)
    bindings = [profile_dict['trade_binding']['binding_id']] if profile_dict.get('trade_binding') else []
    rights = {
        'client_id': client_id,
        'bindings': bindings,
        'download': 'PrepareHistory' in profile_dict.get('operations', []),
        'writes_enabled': False,
    }
    proxy_cfg = {
        'channel': {
            'route': {'route_id': rid, 'executor_id': 'qmt-proxy', 'route_epoch': 1},
            'secret_hex': secrets.token_hex(32),
            'profile': profile_dict,
            'max_frame': 2097152,
            'transport': {'kind': 'mock-shm'},
            'connect_seconds': 30,
            'io_seconds': 30,
            'reconnect_seconds': 1,
            'max_pending': 32,
        },
        'endpoint': listen_addr,
        'listen_host': listen,
        'server_name': server_name,
        'port': port,
        'source_id': rid,
        'workers': 8,
        'rpc_timeout_seconds': 60,
        'reconnect_grace': 120,
        'heartbeat_seconds': 5,
        'max_page_tokens': 256,
        'page_ttl_seconds': 300,
        'page_size': 512,
        'clients': {fp: rights},
    }
    save('proxy.json', proxy_cfg)
    assert generate(pair / 'sdk') == 0
    save('pair.json', build_manifest(pair, ''))


@pytest.mark.parametrize('role', ['collection', 'business'])
def test_refresh_pair_reuses_credentials_and_installs_into_existing_model(tmp_path, monkeypatch, role):
    from manager import install
    from manager.runtime import ProxyOwner
    from manager.service import ApiError
    from proxy import pair as generator
    from proxy.manifest import verify_manifest
    from proxy.paper_config import market_profile

    qmt = tmp_path / 'qmt'
    (qmt / 'python').mkdir(parents=True)
    model = qmt / 'python' / 'WT_MODEL.py'
    model.write_text('# compiled QMT model')
    ctrl = ManagerController(tmp_path / 'manager', sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    instance = ctrl.create_instance({'role': role, 'port': 21573, 'qmt': str(qmt), 'model': model.stem,
                                     'account_id': '66001234'})
    instance_id = instance['instance_id']
    directory = Path(instance['pair'])
    ctrl.install_agent(instance_id)
    old_strategy = model.read_bytes()
    old_manifest = (directory / 'pair.json').read_bytes()
    old_digest = sha256(old_manifest).hexdigest()
    registered = ctrl.instances.rows()
    assert ctrl.instances.default()[3] == old_digest
    preserved = {name: (directory / name).read_bytes() for name in (
        'proxy.json', 'ca.pem', 'ca.key', 'server.pem', 'server.key', 'client.json', 'client.id', 'client.pem', 'client.key')}
    channel = json.loads(preserved['proxy.json'])['channel']
    monkeypatch.setattr(generator, '_prepare_runtime', lambda *_: ('# frozen runtime', {'runtime_sha256': 'a' * 64}))

    with ProxyOwner(directory, None):
        with pytest.raises(ApiError, match='先停止'):
            ctrl.refresh_agent_pair(instance_id)

    original_replace = install.os.replace

    def reject_strategy_publish_once(src, dst):
        if Path(src).parent.name == 'pair-refresh-pending' and Path(dst) == directory / 'strategy.py':
            raise OSError('mock publish interruption')
        return original_replace(src, dst)

    with monkeypatch.context() as patch_publish:
        patch_publish.setattr(install.os, 'replace', reject_strategy_publish_once)
        with pytest.raises(ApiError, match='mock publish interruption'):
            ctrl.refresh_agent_pair(instance_id)
    verify_manifest(directory)
    assert (directory / 'strategy.py').read_bytes() == model.read_bytes() == old_strategy
    assert (directory / 'pair.json').read_bytes() == old_manifest
    assert ctrl.instances.default()[3] == old_digest
    assert ctrl.instances.rows() == registered

    runtime = ctrl._runtime_for_row(ctrl._require_instance(instance_id))
    with runtime.maintain_pair() as root:
        pending = root / 'pair-refresh-pending'
        previous = pending / 'previous'
        previous.mkdir(parents=True)
        (previous / 'strategy.py').write_bytes(old_strategy)
        (previous / 'pair.json').write_bytes(old_manifest)
        (directory / 'sdk').rename(previous / 'sdk')
        (directory / 'sdk').mkdir()
        (pending / 'next.json').write_text('{}')
        (pending / 'discarded-sdk').mkdir()
        (pending / 'discarded-sdk' / 'leftover.py').touch()
        (directory / 'strategy.py').write_text('# interrupted publication')
        assert install.recover_pair_refresh(directory, root) is None
        assert not pending.exists()
        verify_manifest(directory)

    server = ManagerHttpServer(ctrl)
    server.start()
    try:
        code, _, raw = _http_request(server.base_url + f'/api/instances/{instance_id}/agent/refresh-pair',
                                     method='POST', headers={'X-Qmt-Manager-Token': server.token}, body={})
    finally:
        server.close()
    assert code == 200
    result = json.loads(raw)
    assert result['updated'] and result['instance']['pair'] == instance['pair']
    assert result['instance']['instance_id'] == instance_id
    assert result['instance'].get('trade_route') == instance.get('trade_route')
    assert not result['instance']['agent_check']['steps'][2]['ok']
    backup = Path(result['backup'])
    assert (backup / 'strategy.py').read_bytes() == old_strategy
    assert (backup / 'pair.json').read_bytes() == old_manifest
    assert (backup / 'sdk/qmt/proxy/v1/history_pb2.py').is_file()
    assert all((directory / name).read_bytes() == data for name, data in preserved.items())
    verify_manifest(directory)
    new_digest = sha256((directory / 'pair.json').read_bytes()).hexdigest()
    assert new_digest != old_digest
    assert ctrl.instances.default()[3] == new_digest
    assert ctrl.instances.rows() == registered
    new_strategy = (directory / 'strategy.py').read_bytes()
    embedded = next(node.value for node in ast.parse(new_strategy).body if isinstance(node, ast.Assign)
                    and getattr(node.targets[0], 'id', None) == '_settings')
    assert ast.literal_eval(embedded) == dict(channel, profile=market_profile(channel['profile']))
    assert b'def encode_bar_response(' in new_strategy and b'== HISTORY_WIRE' in new_strategy
    assert model.read_bytes() == old_strategy
    # A previous build could complete the pair refresh with the old digest still registered.
    with closing(sqlite3.connect(ctrl.instances.file)) as db, db:
        db.execute('UPDATE instances SET manifest_sha256=? WHERE pair=?', (old_digest, registered[0][0]))
    assert ctrl.instances.rows() == []
    with patch.object(runtime, '_start', return_value={'state': 'starting'}) as start:
        runtime.start()
        start.assert_called_once_with(manifest_digest=new_digest)
    with patch.object(install, 'install_agent', return_value=('已安装', None)) as deploy:
        ctrl.install_agent(instance_id)
        deploy.assert_called_once()
    with patch.object(ctrl, 'sdk_collector', side_effect=AssertionError('published files should be reused')):
        assert not ctrl.refresh_agent_pair(instance_id)['updated']
    assert ctrl.instances.default()[3] == new_digest
    assert ctrl.instances.rows() == registered

    with runtime.maintain_pair() as root:
        pending = root / 'pair-refresh-pending'
        backup.parent.rename(pending)
    with closing(sqlite3.connect(ctrl.instances.file)) as db, db:
        db.execute('UPDATE instances SET manifest_sha256=? WHERE pair=?', (old_digest, registered[0][0]))
    with patch.object(ctrl, 'sdk_collector', side_effect=AssertionError('published files should be reused')):
        assert ctrl.refresh_agent_pair(instance_id)['updated']
    assert not pending.exists()
    assert ctrl.instances.default()[3] == new_digest
    verify_manifest(directory)
    ctrl.install_agent(instance_id)
    assert model.read_bytes() == new_strategy


def test_managed_pair_requires_explicit_rebind_before_use(tmp_path, monkeypatch):
    from manager import install
    from proxy import pair as generator
    from proxy.manifest import verify_manifest

    qmt = tmp_path / 'qmt'
    (qmt / 'python').mkdir(parents=True)
    ctrl = ManagerController(tmp_path / 'manager', sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        instance = ctrl.create_instance({'role': 'collection', 'port': 21573, 'qmt': str(qmt), 'model': 'WT_MODEL'})
        instance_id = instance['instance_id']
        directory = Path(instance['pair'])
        original_manifest = (directory / 'pair.json').read_bytes()
        original = json.loads((directory / 'proxy.json').read_bytes())
        original_dir = directory.with_name('original-pair')
        directory.rename(original_dir)
        _mock_pair_creator(pair=directory, sdk_path=qmt, license_file=original_dir / 'CPYTHON-LICENSE.txt',
                           profile_dict=original['channel']['profile'], listen='127.0.0.1',
                           server_name='localhost', port=21573)
        verify_manifest(directory)
        replacement = (directory / 'pair.json').read_bytes()
        assert (directory / 'ca.pem').read_bytes() != (original_dir / 'ca.pem').read_bytes()

        ctrl.update_instance(instance_id, {'qmt': str(qmt), 'model': 'WT_MODEL'})
        runtime = ctrl._runtime_for_row(ctrl._require_instance(instance_id))
        with runtime.maintain_pair() as root:
            record = root / ('pair-backup-' + uuid.uuid4().hex)
            (record / 'previous').mkdir(parents=True)
            (record / 'previous' / 'pair.json').write_bytes(original_manifest)
            (record / 'next.json').write_bytes(replacement)
            pending = root / 'pair-refresh-pending'
            record.rename(pending)
        with pytest.raises(ApiError, match='切换绑定配对目录'):
            ctrl.refresh_agent_pair(instance_id)
        assert pending.is_dir()
        with pytest.raises(ApiError, match='独立配对目录') as blocked:
            ctrl.attach_pair(instance_id, {'pair': str(directory)})
        assert blocked.value.status == 409
        assert ctrl.instances.default()[3] == install.digest(original_manifest)
        pending.rename(record)
        with patch.object(runtime, '_start') as start, patch.object(runtime, '_stop') as stop, \
                patch.object(ctrl, '_sync_instance_public_files') as publish:
            for command in (ctrl.refresh_agent_pair, ctrl.install_agent, ctrl.start_proxy, ctrl.restart_proxy):
                with pytest.raises(ApiError, match='切换绑定配对目录'):
                    command(instance_id)
            with pytest.raises(ApiError, match='切换绑定配对目录'):
                ctrl.save_network(instance_id, {'listen': '127.0.0.1', 'server': 'localhost',
                                                'port': 21575, 'restart': True})
            assert ctrl.guardian_tick() == []
            # A running instance may retain intent from a previous, valid start.
            ctrl._desired_running[instance_id] = True
            actions = ctrl.guardian_tick()
            assert len(actions) == 1 and actions[0]['action'] == 'failed'
            assert '切换绑定配对目录' in actions[0]['error']
            assert ctrl.guardian_tick() == []
            start.assert_not_called()
            stop.assert_not_called()
            publish.assert_not_called()
        assert not (qmt / 'python' / 'WT_MODEL.py').exists()
        assert not (directory / '.manager' / 'network.json').exists()
        assert ctrl.instances.default()[3] == install.digest(original_manifest)
        assert ctrl.instances.rows() == []
        assert (directory / 'pair.json').read_bytes() == replacement

        record.rename(pending)
        selected = tmp_path / 'selected-pair'
        _mock_pair_creator(pair=selected, sdk_path=qmt, license_file=original_dir / 'CPYTHON-LICENSE.txt',
                           profile_dict=original['channel']['profile'], listen='127.0.0.1',
                           server_name='localhost', port=21573)
        assert ctrl.attach_pair(instance_id, {'pair': str(selected)})['instance_id'] == instance_id
        assert pending.is_dir()
        assert ctrl.instances.default()[3] == install.digest((selected / 'pair.json').read_bytes())
        rebound_runtime = ctrl._runtime_for_row(ctrl._require_instance(instance_id))
        with patch.object(rebound_runtime, '_start') as start:
            assert ctrl.guardian_tick() == []
            start.assert_not_called()
        monkeypatch.setattr(generator, '_prepare_runtime', lambda *_: ('# frozen runtime', {'runtime_sha256': 'a' * 64}))
        assert ctrl.refresh_agent_pair(instance_id)['updated']
        verify_manifest(selected)
        assert ctrl.instances.rows()
        ctrl.install_agent(instance_id)
        assert (qmt / 'python' / 'WT_MODEL.py').read_bytes() == (selected / 'strategy.py').read_bytes()
    finally:
        ctrl.close()


def test_child_and_certificate_operations_refuse_replaced_pair(tmp_path):
    from shutil import copy2
    from proxy.manifest import verify_manifest

    qmt = tmp_path / 'qmt'
    qmt.mkdir()
    ctrl = ManagerController(tmp_path / 'manager', sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        instance = ctrl.create_instance({'role': 'business', 'port': 21576, 'qmt': str(qmt), 'model': 'WT_MODEL',
                                         'account_id': '66001234', 'initial_route': 'local_paper'})
        instance_id = instance['instance_id']
        pair = Path(instance['pair'])
        original = json.loads((pair / 'proxy.json').read_bytes())
        replacement = tmp_path / 'replacement'
        _mock_pair_creator(pair=replacement, sdk_path=qmt, license_file=pair / 'CPYTHON-LICENSE.txt',
                           profile_dict=original['channel']['profile'], listen='127.0.0.1',
                           server_name='localhost', port=21576)
        runtime = ctrl._runtime_for_row(ctrl._require_instance(instance_id))

        def released_old_generation():
            for path in replacement.iterdir():
                if path.is_file():
                    copy2(path, pair / path.name)
            verify_manifest(pair)
            return {'state': 'stopped', 'pid': None}

        with patch.object(runtime, '_stop', side_effect=released_old_generation):
            with pytest.raises(ApiError, match='Proxy 启动时配对清单已变化'):
                ctrl.restart_proxy(instance_id)
        assert runtime.status()['last_error'] == 'PairManifestChanged'
        assert ctrl.guardian_tick() == []
        assert not ctrl._desired_running[instance_id]

        with patch.object(identity, 'issue') as sign, patch.object(identity, 'set_writes') as writes:
            for command, payload in ((ctrl.issue_client, {'alias': 'test-readonly'}),
                                     (ctrl.rotate_client, {}),
                                     (ctrl.set_client_writes, {'client_id': 'test', 'writes_enabled': True})):
                with pytest.raises(ApiError, match='切换绑定配对目录'):
                    command(instance_id, payload)
            sign.assert_not_called()
            writes.assert_not_called()
        assert not (pair / 'client-registry.sqlite3').exists()
    finally:
        ctrl.close()


def _write_contracts_json(path: Path) -> Path:
    data = {
        'SSE': {
            '510300': {'product': 'ETF', 'name': '沪深300ETF'},
            '600519': {'product': 'STK', 'name': '贵州茅台'},
        },
        'SZSE': {
            '000001': {'product': 'STK', 'name': '平安银行'},
        },
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return path


def _http_request(url: str, *, method: str = 'GET', headers: dict | None = None, body: dict | None = None):
    hdrs = dict(headers or {})
    raw = None
    if body is not None:
        raw = json.dumps(body).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class DualMockTerminal:
    """Mock QMT terminal that tracks BOTH market/ref and trade/account calls."""

    generation = 1

    def __init__(self, *, account_id='66001234', cash='500000', observed_ms=None):
        self.account_id = account_id
        self.cash = cash
        self.observed_ms = observed_ms if observed_ms is not None else STAMP
        self.ticks = queue.Queue()
        self.calls = []
        self.trade_calls = []
        self.report_seq = 0
        self.orders = {}
        self.fail_get_account = False

    def call(self, op, args, deadline):
        self.calls.append(op)
        if op in paper_config.TRADE_OPS:
            self.trade_calls.append(op)
        if op == 'SetSymbols':
            return {}
        if op == 'GetInstrument':
            return {'instrument': {'stock_code': args['stock_code']}, 'is_trading': True, 'price_tick': '0.001'}
        if op == 'GetTradingDays':
            return {'days': [args['first_day']]}
        if op == 'GetSnapshot':
            return {
                'ticks': [
                    {'instrument': {'stock_code': s}, 'time_ms': STAMP, 'trading_day': DAY, 'last': 10.0}
                    for s in args['codes']
                ]
            }
        if op == 'PollQuotes':
            try:
                return {'ticks': [self.ticks.get_nowait()]}
            except queue.Empty:
                return {'ticks': []}
        if op == 'GetAccount':
            if self.fail_get_account:
                return {'trading_day': DAY, 'observed_at_ms': self.observed_ms, 'rows': []}
            return {
                'trading_day': DAY,
                'observed_at_ms': self.observed_ms,
                'rows': [{
                    'total_assets': self.cash,
                    'available_cash': self.cash,
                    'frozen_cash': '0',
                    'market_value': '0',
                }],
            }
        if op in ('ListPositions', 'ListOrders', 'ListFills'):
            return {'trading_day': DAY, 'observed_at_ms': self.observed_ms, 'rows': [], 'reconciled': []}
        if op == 'PollTradeReports':
            return {'epoch': 'counter-epoch-1', 'first': 1, 'last': 0, 'items': []}
        if op == 'PlaceLimitOrder':
            cmd = args['command']
            self.orders[cmd['command_id']] = cmd
            full_cmd = dict(cmd, account_id=self.account_id, account_type='stock')
            return {
                'schema_version': 'qmt.trade-call-result.v1',
                'command_id': cmd['command_id'],
                'command_sha256': command_digest(full_cmd),
                'operation': cmd['operation'],
                'stage': 'sdk_returned',
                'sdk_entered': True,
                'signal_sent': None,
                'error_code': None,
            }
        if op == 'CancelOrder':
            cmd = args['command']
            full_cmd = dict(cmd, account_id=self.account_id, account_type='stock')
            return {
                'schema_version': 'qmt.trade-call-result.v1',
                'command_id': cmd['command_id'],
                'command_sha256': command_digest(full_cmd),
                'operation': cmd['operation'],
                'stage': 'sdk_returned',
                'sdk_entered': True,
                'signal_sent': True,
                'error_code': None,
            }
        raise SourceError('UNIMPLEMENTED')


def _start_mtls_proxy(pair_dir: Path, terminal: DualMockTerminal, *, port: int = 0, run_generation: str | None = None):
    if not (pair_dir / 'sdk').is_dir() and generate(pair_dir / 'sdk') != 0:
        raise RuntimeError('generate sdk failed')
    sdk_dir = str(pair_dir / 'sdk')
    if sdk_dir not in sys.path:
        sys.path.insert(0, sdk_dir)
    from qmt.proxy.v1 import accounts_pb2_grpc, history_pb2_grpc, market_pb2_grpc
    from qmt.proxy.v1 import orders_pb2_grpc, reference_pb2_grpc, reports_pb2_grpc

    cfg = dict(MARKET_DEFAULTS)
    cfg.update(json.loads((pair_dir / 'proxy.json').read_bytes()))
    server = create_server(cfg, futures.ThreadPoolExecutor(max_workers=8))

    class ProxyService(TradeServices, MarketServices, Services):
        pass

    svc = ProxyService(terminal, cfg)
    svc.pair_directory = pair_dir
    accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server(svc, server)
    orders_pb2_grpc.add_OrderServiceServicer_to_server(svc, server)
    reports_pb2_grpc.add_TradeReportServiceServicer_to_server(svc, server)
    market_pb2_grpc.add_MarketDataServiceServicer_to_server(svc, server)
    history_pb2_grpc.add_HistoryServiceServicer_to_server(svc, server)
    reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(svc, server)

    creds = grpc.ssl_server_credentials(
        [((pair_dir / 'server.key').read_bytes(), (pair_dir / 'server.pem').read_bytes())],
        (pair_dir / 'ca.pem').read_bytes(),
        require_client_auth=True,
    )
    port = server.add_secure_port(f'127.0.0.1:{port}', creds)
    assert port > 0
    svc.init_market()
    if run_generation is not None:
        svc.run_generation = run_generation
    svc.init_trades(pair_dir)
    server.start()

    client_cfg = json.loads((pair_dir / 'client.json').read_bytes())
    client_cfg['endpoint'] = f'127.0.0.1:{port}'
    client_json_path = pair_dir / 'test-client.json'
    client_json_path.write_text(json.dumps(client_cfg), encoding='utf-8')
    svc._test_port = port

    def stop():
        server.stop(0).wait()
        svc.close_market()
        svc.close_trades()

    return svc, client_json_path, stop


def _pointed_client_json(src_client_json: Path, port: int, out_path: Path) -> Path:
    cfg = json.loads(src_client_json.read_bytes())
    cfg['endpoint'] = f'127.0.0.1:{port}'
    out_path.write_text(json.dumps(cfg), encoding='utf-8')
    return out_path


def test_http_security_assets_and_ticket(tmp_path: Path):
    ctrl = ManagerController(tmp_path / 'state')
    srv = ManagerHttpServer(ctrl)
    srv.start()
    try:
        # Bad Host -> 403
        code, _, _ = _http_request(srv.base_url + '/api/bootstrap', headers={
            'Host': 'evil.example:9999',
            'X-Qmt-Manager-Token': srv.token,
        })
        assert code == 403

        # Missing token -> 403
        code, _, _ = _http_request(srv.base_url + '/api/bootstrap')
        assert code == 403

        # Cross-origin POST -> 403
        code, _, _ = _http_request(srv.base_url + '/api/preferences', method='POST', headers={
            'X-Qmt-Manager-Token': srv.token,
            'Origin': 'http://evil.example',
        }, body={'theme': 'dark'})
        assert code == 403

        # Single-use launch ticket -> Set-Cookie works for API
        ticket_url = srv.launch_url()
        code, hdrs, html_bytes = _http_request(ticket_url)
        assert code == 200
        html = html_bytes.decode('utf-8')
        assert 'http://' not in html and 'https://' not in html

        jar = cookies.SimpleCookie()
        jar.load(hdrs['Set-Cookie'])
        cookie_hdr = 'qmt_mgr_session=' + jar['qmt_mgr_session'].value
        code, _, boot_bytes = _http_request(srv.base_url + '/api/bootstrap', headers={'Cookie': cookie_hdr})
        assert code == 200
        assert json.loads(boot_bytes)['schema'] == 'qmt.manager-ui.v1'

        # Replay same single-use ticket must NOT set session cookie again
        code, hdrs2, _ = _http_request(ticket_url)
        assert code == 200
        assert 'Set-Cookie' not in hdrs2

        # Offline CSS, JS & brand icons served cleanly with zero CDN URLs
        for asset in ('/styles.css', '/app.js'):
            code, _, body = _http_request(srv.base_url + asset)
            assert code == 200
            text = body.decode('utf-8')
            assert 'cdn.tailwindcss' not in text and 'fonts.googleapis' not in text

        from manager import autostart, tray
        assert tray.ICON_PATH.is_file() and autostart.ICON_FILE.is_file()
        code, hdrs_svg, svg_bytes = _http_request(srv.base_url + '/favicon.svg')
        assert code == 200 and 'image/svg+xml' in hdrs_svg.get('Content-Type', '')
        assert b'</svg>' in svg_bytes
        code, hdrs_ico, ico_bytes = _http_request(srv.base_url + '/favicon.ico')
        assert code == 200 and 'image/x-icon' in hdrs_ico.get('Content-Type', '')
        assert ico_bytes[:6] == b'\x00\x00\x01\x00\x04\x00'
    finally:
        srv.close()
        ctrl.close()


def test_manager_supervisor_recovers_once_then_honours_web_exit(tmp_path, monkeypatch):
    """Use the release entry point, no browser, no real instances or QMT."""
    import os
    import signal
    import subprocess
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    from project_support import qmt_manager_build as builder
    builder.write_directory(tmp_path, builder.release_sources(ROOT))
    log = tmp_path / 'manager-lifecycle.log'
    args = [sys.executable, '-I', '-B', str(tmp_path / 'src/QmtAdapters/qmt_manager.py'),
            '--no-browser', '--no-tray']
    env = dict(os.environ, QMT_MANAGER_RUNTIME_DIR=str(tmp_path))
    runner = subprocess.Popen(args, cwd=tmp_path, env=env)

    def wait_ready(previous=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert runner.poll() is None, 'manager supervisor exited early'
            path = next(tmp_path.glob('.manager-server-*.json'), None)
            if path and log.exists():
                info = json.loads(path.read_text(encoding='utf-8'))
                if info['pid'] != previous and f"pid={info['pid']} ready " in log.read_text(encoding='utf-8'):
                    return info
            time.sleep(0.05)
        pytest.fail('manager did not become ready')

    def request(info, shutdown=False):
        status, _, body = _http_request(
            info['base_url'] + ('/api/system/shutdown' if shutdown else '/api/bootstrap'),
            headers={'X-Qmt-Manager-Token': info['token']},
            method='POST' if shutdown else 'GET', body={} if shutdown else None)
        assert status == 200
        return json.loads(body)

    try:
        first = wait_ready()
        assert request(first)['instances'] == []
        # A second launch must only wake the original service.
        subprocess.run(args, cwd=tmp_path, env=env, timeout=15, check=True)
        assert request(first)['instances'] == []
        os.kill(first['pid'], signal.SIGTERM)
        second = wait_ready(first['pid'])
        assert request(second)['instances'] == []
        assert request(second, shutdown=True) == {'stopping': True}
        assert runner.wait(timeout=10) == 0
        events = log.read_text(encoding='utf-8')
        assert events.count('unexpected_exit') == 1
        assert 'recovery=True' in events and 'exit_requested source=web' in events
        assert all(info['token'] not in events for info in (first, second))
        assert not list(tmp_path.glob('.manager-server-*.json'))
    finally:
        if runner.poll() is None:
            for path in tmp_path.glob('.manager-server-*.json'):
                try:
                    request(json.loads(path.read_text(encoding='utf-8')), shutdown=True)
                except (OSError, AssertionError):
                    pass
            try:
                runner.wait(timeout=5)
            except subprocess.TimeoutExpired:
                runner.kill()
                runner.wait()


def test_manager_recovery_skips_autostart_and_confirms_tray_quit(tmp_path, monkeypatch):
    import ctypes
    events = []
    monkeypatch.setenv('QMT_MANAGER_RUNTIME_DIR', str(tmp_path))
    manager = Manager(state_root=tmp_path, no_browser=True, no_tray=True,
                      recovering=True, lifecycle=events.append)
    with patch.object(ManagerController, 'start_on_boot') as auto, \
            patch.object(ctypes, 'windll', create=True) as dll:
        assert manager.start()
        try:
            auto.assert_not_called()
            dll.user32.MessageBoxW.side_effect = [2, 1]
            manager._confirm_tray_exit()
            assert not events and not manager._stop_event.is_set()
            assert not manager.controller.exit_notice.is_set()
            manager._confirm_tray_exit()
            assert events == ['tray'] and manager._stop_event.is_set()
            assert manager.controller.exit_notice.is_set()
            status, _, body = _http_request(manager.server.base_url + '/api/system/exit-notice',
                                           headers={'X-Qmt-Manager-Token': manager.server.token})
            assert status == 200 and json.loads(body) == {'closing': True}
        finally:
            manager.close()


def test_exit_waits_for_every_proxy_and_refuses_inflight_changes(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from manager.service import ApiError
    ctrl = ManagerController(tmp_path)
    rows = [dict(name=i, instance_id=i, auto_restart_guard=True, role=i)
            for i in ('business', 'collection')]
    monkeypatch.setattr(ctrl.instances, 'list_managed', lambda: rows)
    runtimes = {row['name']: Mock() for row in rows}
    for name, runtime in runtimes.items():
        ctrl._desired_running[name] = True
        runtime.status.return_value = dict(state='ready', pid=101, generation=name)
        runtime.stop_and_wait.return_value = dict(state='stopped', pid=None)
    monkeypatch.setattr(ctrl, '_runtime_for_row', lambda row: runtimes[row['name']])
    with ctrl.changing(), pytest.raises(ApiError, match='操作正在进行'):
        ctrl.stop_managed_proxies()
    runtimes['business'].stop_and_wait.side_effect = TimeoutError('timeout')
    with pytest.raises(ApiError, match='business'):
        ctrl.stop_managed_proxies()
    assert not ctrl.exit_notice.is_set()
    for name, runtime in runtimes.items():
        runtime.stop_and_wait.assert_called_once_with(name)
        assert not ctrl._desired_running[name]
    runtimes['collection'].status.return_value = dict(state='stopped', pid=None)
    runtimes['business'].stop_and_wait.side_effect = None
    ctrl.stop_managed_proxies()
    assert runtimes['collection'].stop_and_wait.call_count == 1
    with pytest.raises(ApiError, match='正在停止'), ctrl.changing():
        pytest.fail('accepted a new mutation while closing')


def test_manager_detects_terminated_http_thread(tmp_path, monkeypatch):
    monkeypatch.setenv('QMT_MANAGER_RUNTIME_DIR', str(tmp_path))

    def stop_listener(event):
        assert event == 'ready'
        manager.server._httpd.shutdown()

    manager = Manager(state_root=tmp_path, no_browser=True, no_tray=True, lifecycle=stop_listener)
    with pytest.raises(RuntimeError, match='HTTP 服务线程意外退出'):
        manager.run()
    assert not manager._server_info_path().exists()


def test_manager_recovery_is_bounded(tmp_path):
    import qmt_manager
    with patch.object(qmt_manager.multiprocessing, 'get_context') as spawn, \
            patch.object(qmt_manager.time, 'sleep') as sleep:
        context = spawn.return_value
        context.RawValue.side_effect = lambda *args: SimpleNamespace(value=qmt_manager._READY)
        context.Process.return_value.exitcode = 42
        assert qmt_manager._supervise(None, tmp_path) == 1
        assert context.Process.call_count == 4
        assert [c.args[0] for c in sleep.call_args_list] == [1, 2, 4]
        assert 'recovery_limit' in (tmp_path / 'manager-lifecycle.log').read_text(encoding='utf-8')


def test_startup_icon_refresh_uses_existing_manager_shortcut(tmp_path: Path, monkeypatch):
    from manager import autostart

    monkeypatch.setattr(autostart, 'os', SimpleNamespace(name='nt'))
    link, owner, target, args = autostart._manager_spec(tmp_path)
    with patch.object(autostart, '_shell_link', return_value=False) as shell_link:
        autostart.refresh_manager_icon(tmp_path)
        shell_link.assert_not_called()
        link.write_bytes(b'shortcut owned by a different installation')
        autostart.refresh_manager_icon(tmp_path)
        shell_link.assert_called_once_with(link, owner, target, args, 'refresh-icon')
    assert link.read_bytes() == b'shortcut owned by a different installation'


def test_collection_acceptance_uses_dedicated_port_and_pair(tmp_path: Path, monkeypatch):
    from manager import runtime, setup

    monkeypatch.setattr(sys, 'path', sys.path.copy())
    import windows_collection as acceptance

    build = tmp_path / 'build'
    manager = build / 'manager'
    manager.mkdir(parents=True)
    qmt = tmp_path / 'qmt'
    (qmt / 'python').mkdir(parents=True)
    monkeypatch.setattr(acceptance, 'BUILD', build)
    monkeypatch.setattr(acceptance, 'os', SimpleNamespace(name='nt'))

    with (patch.object(setup, 'new_pair') as new_pair,
          patch.object(runtime, 'ProxyRuntime') as proxy_runtime):
        proxy_runtime.return_value.start.return_value = {'state': 'ready', 'endpoint': '127.0.0.1:19555'}
        proxy_runtime.return_value.status.return_value = {'state': 'ready', 'endpoint': '127.0.0.1:19555',
                                                          'components': {}}
        for action in ('prepare', 'status'):
            monkeypatch.setattr(sys, 'argv', ['windows_collection.py', action, '--manager', str(manager),
                                            '--qmt', str(qmt), '--port', '19555'])
            acceptance.main()
        pair = build / 'collection-validation/proxy-19555/collection/pair'
        assert new_pair.call_count == 1
        assert new_pair.call_args.args[0] == pair
        assert new_pair.call_args.args[6] == 19555
        assert 'symbols' not in json.loads(new_pair.call_args.kwargs['approved_profile'])['collection']
        assert not (pair.parent / 'work').exists()
        assert [call.args[0] for call in proxy_runtime.call_args_list] == [pair, pair]


@pytest.mark.parametrize('phase', [2, 5])
def test_legacy_counter_requires_reconciled_commands(tmp_path, phase):
    from manager.capabilities import business_profile
    from manager.setup import BASE_PROFILE, create_pair_with_collector
    from proxy import trade_mode

    pair = tmp_path / 'pair'
    qmt = tmp_path / 'qmt'
    qmt.mkdir()
    profile = business_profile(json.loads(BASE_PROFILE.read_bytes()), '66001234', 'gj-live')
    create_pair_with_collector(pair, qmt_dir=qmt, approved_profile_dict=profile,
                               sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    store = Instances(tmp_path)
    store.activate(pair, str(qmt), 'WT_QMT_PROXY', str(qmt / 'pythonw.exe'), str(ROOT / 'LICENSE'), 0)
    route = trade_route.route_file(pair)
    route.unlink(missing_ok=True)
    trade_mode.change(pair, json.loads((pair / 'proxy.json').read_bytes())['source_id'], False, True)
    from manager.runtime import ProxyRuntime
    with ProxyRuntime(pair).maintain_pair():
        with pytest.raises(RuntimeError, match='停止当前 Proxy'):
            store.migrate_legacy(tmp_path)
        assert not route.exists() and not store.list_managed()
    with closing(sqlite3.connect(pair / 'trade.sqlite3')) as db:
        db.execute('CREATE TABLE commands(phase INTEGER, reconciled INTEGER)')
        db.execute('INSERT INTO commands VALUES (?, 0)', (phase,))
        db.commit()
        with pytest.raises(RuntimeError, match='未核清'):
            store.migrate_legacy(tmp_path)
        assert not route.exists()
        assert store.list_managed() == []
        db.execute('UPDATE commands SET reconciled=1')
        db.commit()
    store.migrate_legacy(tmp_path)
    assert json.loads(route.read_bytes())['mode'] == 'qmt_counter'


def test_legacy_multi_pair_migration_retries_cleanly_after_pending_block(tmp_path: Path):
    from manager.capabilities import business_profile
    from manager.setup import BASE_PROFILE, create_pair_with_collector
    from proxy import trade_mode

    qmt = tmp_path / 'qmt'
    qmt.mkdir()
    base = json.loads(BASE_PROFILE.read_bytes())
    pair1, pair2 = tmp_path / 'pair1', tmp_path / 'pair2'
    create_pair_with_collector(pair1, qmt_dir=qmt, approved_profile_dict=business_profile(base, '66001234', 'gj-1'),
                               port=18443, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    create_pair_with_collector(pair2, qmt_dir=qmt, approved_profile_dict=business_profile(base, '66005678', 'gj-2'),
                               port=18444, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    store = Instances(tmp_path)
    store.activate(pair2, str(qmt), 'WT_QMT_PROXY', str(qmt / 'pythonw.exe'), str(ROOT / 'LICENSE'), 0)
    store.activate(pair1, str(qmt), 'WT_QMT_PROXY', str(qmt / 'pythonw.exe'), str(ROOT / 'LICENSE'), 1)
    route1, route2 = trade_route.route_file(pair1), trade_route.route_file(pair2)
    route1.unlink(missing_ok=True)
    route2.unlink(missing_ok=True)
    trade_mode.change(pair2, json.loads((pair2 / 'proxy.json').read_bytes())['source_id'], False, True)
    with closing(sqlite3.connect(pair2 / 'trade.sqlite3')) as db:
        db.execute('CREATE TABLE commands(phase INTEGER, reconciled INTEGER)')
        db.execute('INSERT INTO commands VALUES (5, 0)')
        db.commit()
        with pytest.raises(RuntimeError, match='未核清'):
            store.migrate_legacy(tmp_path)
        assert not route2.exists()
        assert store.list_managed() == []
        db.execute('UPDATE commands SET reconciled=1')
        db.commit()
    # 注入第二个实例写入登记中途失败，核实重试能补齐剩余未迁移配对。
    real_add = store.add_managed
    calls = {'n': 0}

    def fail_second(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 2:
            raise OSError('simulated write interruption')
        return real_add(*args, **kwargs)

    with patch.object(store, 'add_managed', side_effect=fail_second):
        with pytest.raises(OSError, match='simulated write interruption'):
            store.migrate_legacy(tmp_path)
    assert len(store.list_managed()) == 1
    migrated = store.migrate_legacy(tmp_path)
    assert len(migrated) == 2
    assert json.loads(route1.read_bytes())['mode'] == 'local_paper'
    assert json.loads(route2.read_bytes())['mode'] == 'qmt_counter'


def test_legacy_migration_and_smoke_imports(tmp_path: Path):
    from manager import autostart

    assert callable(autostart.manager_enabled)
    assert Manager is not None

    state_root = tmp_path / 'state'
    qmt_biz = tmp_path / 'qmt-gj-live'
    qmt_biz.mkdir(parents=True)
    contracts = _write_contracts_json(tmp_path / 'contracts.json')
    adapters_dir = tmp_path / 'adapters'
    adapters_dir.mkdir()
    for dll in ('ParserQmtProxy.dll', 'QmtProxySdk.dll', 'QuoteFactory.exe', 'WtDataStorage.dll'):
        (adapters_dir / dll).write_bytes(b'mock')
    helper_dll = tmp_path / 'WtDtHelper.dll'
    helper_dll.write_bytes(b'helper')

    # Prepare legacy biz pair & collection pair via setup.create_pair_with_collector
    from manager.capabilities import business_profile
    from manager.setup import BASE_PROFILE, create_pair_with_collector
    from proxy.collection_profile import collection_profile

    base = json.loads(BASE_PROFILE.read_bytes())
    biz_pair = state_root / 'legacy-biz-pair'
    create_pair_with_collector(
        biz_pair, qmt_dir=qmt_biz, approved_profile_dict=business_profile(base, '66001234', 'gj-live'),
        sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator,
    )
    col_pair = state_root / 'collection' / 'pair'
    create_pair_with_collector(
        col_pair, qmt_dir=qmt_biz, approved_profile_dict=collection_profile(base, ['510300.SH', '600519.SH']),
        port=18444, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator,
    )

    # Write legacy default_instance and legacy collection.json
    store = Instances(state_root)
    store.activate(biz_pair, str(qmt_biz), 'WT_QMT_PROXY', str(qmt_biz / 'pythonw.exe'), str(ROOT / 'LICENSE'), 0)
    col_cfg_path = state_root / 'collection' / 'collection.json'
    col_cfg_path.write_text(json.dumps({
        'pair': str(col_pair),
        'model': 'WT_QMT_COLLECTION',
        'work': str(state_root / 'collection' / 'work'),
        'archive': str(state_root / 'collection' / 'history'),
        'adapters': str(adapters_dir),
        'data_helper': str(helper_dll),
        'contracts': str(contracts),
    }), encoding='utf-8')

    real_add = store.add_managed

    def fail_legacy_collection(**kwargs):
        if kwargs['role'] == 'collection':
            raise OSError('simulated legacy collection registration interruption')
        return real_add(**kwargs)

    with patch.object(store, 'add_managed', side_effect=fail_legacy_collection):
        with pytest.raises(OSError, match='registration interruption'):
            store.migrate_legacy(state_root)
    assert [row['role'] for row in store.list_managed()] == ['business']

    ctrl = ManagerController(state_root)
    try:
        boot = ctrl.bootstrap()
        roles = sorted(i['role'] for i in boot['instances'])
        assert roles == ['business', 'collection']
        col_inst = next(i for i in boot['instances'] if i['role'] == 'collection')
        assert 'collection' not in col_inst and 'collection_defaults' not in boot
        assert col_inst['static_capabilities']['collection_symbol_count'] == 2
        assert 'storage_root' not in json.dumps(ctrl.export_config())
        assert col_cfg_path.is_file()
        for entry in boot['instances']:
            ctrl.delete_instance(entry['instance_id'])
        assert store.migrate_legacy(state_root) == []
    finally:
        ctrl.close()


def test_wizard_agent_dual_route_collection_snippets_and_guardian(tmp_path: Path):
    state_root = tmp_path / 'state'
    qmt_biz = tmp_path / 'qmt-live'
    (qmt_biz / 'python').mkdir(parents=True)
    qmt_col = tmp_path / 'qmt-sim'
    (qmt_col / 'python').mkdir(parents=True)

    ctrl = ManagerController(
        state_root,
        sdk_collector=_mock_sdk_collector,
        pair_creator=_mock_pair_creator,
    )
    srv = ManagerHttpServer(ctrl)
    srv.start()
    hdrs = {'X-Qmt-Manager-Token': srv.token}

    try:
        # 1. Create business & collection instances via 2-step wizard HTTP API
        code, _, biz_bytes = _http_request(
            srv.base_url + '/api/instances', method='POST', headers=hdrs,
            body={
                'role': 'business',
                'name': '国金实盘网关',
                'qmt': str(qmt_biz),
                'model': 'WT_BIZ_MODEL',
                'port': 18543,
                'account_id': '66001234',
                'binding_id': 'gj-main',
                'initial_route': 'local_paper',
                'paper_broker': {'initial_cash': '50000'},
            },
        )
        assert code == 201
        biz = json.loads(biz_bytes)
        biz_id = biz['instance_id']
        biz_pair = Path(biz['pair'])

        # Static profile has NO paper_broker, full WRITE_OPERATIONS frozen in Agent
        proxy_json = json.loads((biz_pair / 'proxy.json').read_bytes())
        assert 'paper_broker' not in proxy_json['channel']['profile']
        assert proxy_json['channel']['profile']['writes_enabled'] is True
        assert biz['trade_route']['mode'] == 'local_paper'

        # 2. 4-step Agent install flow
        assert biz['agent_check']['steps'][0]['ok'] is True
        assert biz['agent_check']['steps'][1]['ok'] is False
        model_file = qmt_biz / 'python' / 'WT_BIZ_MODEL.py'
        model_file.write_text('# mock compiled QMT model\n', encoding='utf-8')

        code, _, inst_bytes = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/agent/install', method='POST', headers=hdrs, body={}
        )
        assert code == 200
        after_agent = json.loads(inst_bytes)['instance']
        assert after_agent['agent_check']['steps'][2]['ok'] is True
        assert '# mock compiled QMT model' not in model_file.read_text(encoding='utf-8')
        assert model_file.read_bytes() == (biz_pair / 'strategy.py').read_bytes()

        # 3. Create collection instance
        code, _, col_bytes = _http_request(
            srv.base_url + '/api/instances', method='POST', headers=hdrs,
            body={
                'role': 'collection',
                'name': '全推采集网关',
                'qmt': str(qmt_col),
                'model': 'WT_COL_MODEL',
                'port': 18544,
            },
        )
        assert code == 201
        col = json.loads(col_bytes)
        col_id = col['instance_id']

        profile = json.loads((Path(col['pair']) / 'proxy.json').read_bytes())['channel']['profile']
        assert profile['collection'] == {'markets': ['SH', 'SZ'], 'products': ['STOCK', 'ETF']}
        assert 'ListInstruments' in profile['operations'] and not profile['writes_enabled']
        assert 'collection' not in col and 'trade_route' not in col
        assert col['static_capabilities']['role'] == 'collection'
        model_file = qmt_col / 'python' / 'WT_COL_MODEL.py'
        model_file.write_text('# mock compiled model')
        ctrl.install_agent(col_id)
        assert model_file.read_bytes() == (Path(col['pair']) / 'strategy.py').read_bytes()
        for removed in ('settings', 'quotefactory/start', 'quotefactory/stop', 'archive/retry'):
            code, _, _ = _http_request(
                srv.base_url + f'/api/instances/{col_id}/collection/{removed}', method='POST', headers=hdrs, body={}
            )
            assert code == 404
        assert not list(state_root.rglob('collection.json'))

        # 4. Issue read-only cert (default) + writable cert, verify alias, schema & cert isolation
        code, _, issue_ro_bytes = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/clients/issue', method='POST', headers=hdrs,
            body={'alias': '观衡只读观察', 'download': True},
        )
        assert code == 200
        issued_ro = json.loads(issue_ro_bytes)
        ro_cid = issued_ro['client_id']
        assert issued_ro['writes_enabled'] is False
        assert Path(issued_ro['client_json']).is_file()
        assert not Path(issued_ro['client_json']).is_relative_to(biz_pair)  # 私钥存于 pair 目录之外

        code, _, issue_rw_bytes = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/clients/issue', method='POST', headers=hdrs,
            body={'alias': 'WT实盘策略', 'download': True, 'writes_enabled': True},
        )
        assert code == 200
        issued_rw = json.loads(issue_rw_bytes)
        rw_cid = issued_rw['client_id']
        assert issued_rw['writes_enabled'] is True

        code, _, _ = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/clients/alias', method='POST', headers=hdrs,
            body={'client_id': rw_cid, 'alias': 'WT八ETF实盘'},
        )
        assert code == 200

        # Bootstrap must NEVER leak bundle/key_file paths
        code, _, boot_cli_bytes = _http_request(srv.base_url + '/api/bootstrap', headers=hdrs)
        assert code == 200
        biz_boot = next(i for i in json.loads(boot_cli_bytes)['instances'] if i['instance_id'] == biz_id)
        for c_entry in biz_boot['clients']:
            assert 'bundle' not in c_entry and 'key_file' not in c_entry

        code, _, snip_bytes = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/snippets?client_id={rw_cid}', headers=hdrs
        )
        assert code == 200
        snips = json.loads(snip_bytes)
        assert snips['client_alias'] == 'WT八ETF实盘'
        assert snips['client_writes_enabled'] is True
        # 观衡与只读采集器绝不能选到可写证书，即使传入 client_id=rw_cid 也要回落到只读证书！
        assert snips['readonly_client_id'] in {ro_cid, next(c['client_id'] for c in biz_boot['clients'] if c['local'])}
        assert snips['readonly_client_id'] != rw_cid

        wt_online = json.loads(snips['wt_online'])
        assert wt_online['client'] == issued_rw['client_json']
        assert wt_online['binding_id'] == 'gj-main'
        assert wt_online['enable_execution'] is False
        assert 'market_data_root' not in wt_online and 'market_history_root' not in wt_online

        gh_cfg = json.loads(snips['guanheng'])
        assert gh_cfg['qmt_market_client_config'] == issued_ro['client_json']
        assert gh_cfg['account_source'] == 'qmt_proxy'
        assert 'qmt_account_pair_dir' not in gh_cfg and 'qmt_client_stubs' not in gh_cfg
        assert 'qmt_account_snapshot_file' not in gh_cfg
        assert 'qmt_market_capabilities_file' not in gh_cfg
        from guanheng_app.settings import ConsoleSettings
        ConsoleSettings(**gh_cfg)

        ro_obs = json.loads(snips['readonly_observer'])
        assert set(ro_obs) == {'binding_id', 'source_id', 'account_environment'}
        assert ro_obs['binding_id'] == 'gj-main'
        assert 'account_monitor.py' in snips['readonly_observer_cmd']

        # 5. Real mTLS gRPC Dual-Route End-to-End: local_paper <-> qmt_counter
        terminal = DualMockTerminal(account_id='66001234', cash='500000')
        svc1, cjson_local_ro, stop1 = _start_mtls_proxy(biz_pair, terminal)
        cjson_rw = _pointed_client_json(Path(issued_rw['client_json']), svc1._test_port, tmp_path / 'rw-1.json')
        from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as order, reports_pb2 as report
        from sdk.python_client import Client

        try:
            with patch('proxy.trades.now_ms', return_value=STAMP), closing(Client(cjson_rw)) as client:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(client, acct, 'gj-main')
                bal = client.accounts.GetAccount(acct.AccountRequest(binding_id='gj-main'))
                assert bal.available_cash == '50000'
                assert terminal.trade_calls == []  # Zero SHM trade calls in local_paper!

                cmd_id = str(uuid.uuid4())
                req = order.PlaceLimitOrderRequest(
                    key=order.CommandKey(expected=_expected(client), binding_id='gj-main', command_id=cmd_id),
                    instrument={'stock_code': '510300.SH'},
                    side=1,
                    quantity=1000,
                    limit_price='10',
                    expires_at_ms=STAMP + 60000,
                    client_order_id=cmd_id,
                )
                receipt = client.orders.PlaceLimitOrder(req)
                assert receipt.phase in (4, 5)
                assert terminal.trade_calls == []

                # Read report cursor from local_paper ledger
                stream = client.reports.WatchTradeReports(
                    report.WatchTradeReportsRequest(expected=_expected(client), binding_id='gj-main', initial=report.REPLAY_START_EARLIEST_RETAINED)
                )
                first_frame = next(stream)
                assert first_frame.HasField('event')
                paper_cursor = first_frame.event.cursor
                stream.cancel()
        finally:
            stop1()

        assert (biz_pair / 'trade_paper.sqlite3').is_file()
        assert not (biz_pair / 'trade_qmt.sqlite3').exists()

        # Switch route to qmt_counter and restart Proxy
        trade_route.write_route(biz_pair, 'qmt_counter')
        svc2, cjson_local_ro2, stop2 = _start_mtls_proxy(biz_pair, terminal)
        cjson_rw2 = _pointed_client_json(Path(issued_rw['client_json']), svc2._test_port, tmp_path / 'rw-2.json')
        try:
            with closing(Client(cjson_rw2)) as client:
                # Replaying stale local_paper cursor MUST trigger OUT_OF_RANGE!
                with pytest.raises(grpc.RpcError) as exc_info:
                    stream2 = client.reports.WatchTradeReports(
                        report.WatchTradeReportsRequest(expected=_expected(client), binding_id='gj-main', after_cursor=paper_cursor)
                    )
                    next(stream2)
                assert exc_info.value.code() == grpc.StatusCode.OUT_OF_RANGE

                bal2 = client.accounts.GetAccount(acct.AccountRequest(binding_id='gj-main'))
                assert bal2.available_cash == '500000'
                assert 'GetAccount' in terminal.trade_calls
        finally:
            stop2()

        assert (biz_pair / 'trade_qmt.sqlite3').is_file()

        # Switch back to local_paper & reset ledger offline
        trade_route.write_route(biz_pair, 'local_paper', paper_broker={'initial_cash': '50000'})
        code, _, reset_bytes = _http_request(
            srv.base_url + f'/api/instances/{biz_id}/paper-ledger/reset', method='POST', headers=hdrs,
            body={'paper_broker': {'initial_cash': '250000', 'minimum_fee': '10'}},
        )
        assert code == 200
        res_json = json.loads(reset_bytes)
        assert Path(res_json['archive']).is_file()
        assert res_json['instance']['trade_route']['paper_broker']['initial_cash'] == '250000'

        # 6. Guardian crash auto-restart check
        ctrl._desired_running[biz_id] = True
        biz_rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))
        with patch.object(biz_rt, 'status', return_value={'state': 'faulted', 'pid': None}), \
             patch.object(biz_rt, 'start', return_value={'state': 'ready', 'pid': 98765}) as mock_start:
            actions = ctrl.guardian_tick()
            assert mock_start.called
            assert actions[0]['action'] == 'restarted'
        code, _, boot2 = _http_request(srv.base_url + '/api/bootstrap', headers=hdrs)
        assert code == 200
        assert any(ev['event'] == 'auto_restarted' for ev in json.loads(boot2)['guardian']['events'])
    finally:
        srv.close()
        ctrl.close()


def test_certificate_read_write_separation_rotate_and_set_writes(tmp_path: Path):
    """Verify qmt_counter write separation, set_writes live flip, rotate preservation, and built-in read-only."""
    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '实盘权限隔离校验',
            'qmt': str(qmt_dir),
            'model': 'WT_AUTH_TEST',
            'port': 18551,
            'account_id': '66009999',
            'binding_id': 'auth-bind',
            'initial_route': 'qmt_counter',
        })
        biz_id = biz['instance_id']
        pair_dir = Path(biz['pair'])

        # 1. Default issued cert MUST be read-only (writes_enabled=False)
        ro_res = ctrl.issue_client(biz_id, {'alias': '只读客户端'})
        rw_res = ctrl.issue_client(biz_id, {'alias': '实盘客户端', 'writes_enabled': True})
        assert ro_res['writes_enabled'] is False
        assert rw_res['writes_enabled'] is True

        terminal = DualMockTerminal(account_id='66009999', cash='888888')
        svc, cjson_builtin, stop = _start_mtls_proxy(pair_dir, terminal)
        cjson_ro = _pointed_client_json(Path(ro_res['client_json']), svc._test_port, tmp_path / 'ro.json')
        cjson_rw = _pointed_client_json(Path(rw_res['client_json']), svc._test_port, tmp_path / 'rw.json')

        from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as order
        from sdk.python_client import Client

        def _order_req(target=None):
            cid = str(uuid.uuid4())
            return order.PlaceLimitOrderRequest(
                key=order.CommandKey(expected=target, binding_id='auth-bind', command_id=cid),
                instrument={'stock_code': '510300.SH'},
                side=1,
                quantity=100,
                limit_price='10',
                expires_at_ms=int(time.time() * 1000) + 60000,
                client_order_id=cid,
            )

        try:
            # Built-in client: read-only, gets PERMISSION_DENIED on PlaceLimitOrder & CancelOrder
            with closing(Client(cjson_builtin)) as c_bi:
                assert c_bi.accounts.GetAccount(acct.AccountRequest(binding_id='auth-bind')).available_cash == '888888'
                calls_before = list(terminal.calls)
                with pytest.raises(grpc.RpcError) as exc1:
                    c_bi.orders.PlaceLimitOrder(_order_req())
                assert exc1.value.code() == grpc.StatusCode.PERMISSION_DENIED
                with pytest.raises(grpc.RpcError) as exc2:
                    c_bi.orders.CancelOrder(order.CancelOrderRequest(
                        key=order.CommandKey(binding_id='auth-bind', command_id=str(uuid.uuid4())),
                        original_command_id=str(uuid.uuid4()),
                        broker_order_id='brk-1',
                        expires_at_ms=int(time.time() * 1000) + 60000,
                    ))
                assert exc2.value.code() == grpc.StatusCode.PERMISSION_DENIED
                assert terminal.calls == calls_before  # No SHM trade/ref calls leaked

            # Issued default read-only client: PERMISSION_DENIED on write, GetAccount OK
            with closing(Client(cjson_ro)) as c_ro:
                assert c_ro.accounts.GetAccount(acct.AccountRequest(binding_id='auth-bind')).available_cash == '888888'
                with pytest.raises(grpc.RpcError) as exc3:
                    c_ro.orders.PlaceLimitOrder(_order_req())
                assert exc3.value.code() == grpc.StatusCode.PERMISSION_DENIED

                # Live enable writes via set_writes without re-issuing cert!
                ctrl.set_client_writes(biz_id, {'client_id': ro_res['client_id'], 'writes_enabled': True})
                _reconcile_baseline(c_ro, acct, 'auth-bind')
                rec = c_ro.orders.PlaceLimitOrder(_order_req(_expected(c_ro)))
                assert rec.phase == 4

                # Live revoke writes via set_writes -> immediately blocked again!
                ctrl.set_client_writes(biz_id, {'client_id': ro_res['client_id'], 'writes_enabled': False})
                with pytest.raises(grpc.RpcError) as exc4:
                    c_ro.orders.PlaceLimitOrder(_order_req())
                assert exc4.value.code() == grpc.StatusCode.PERMISSION_DENIED

            # Writable cert succeeds, and rotate/re-issue preserves writes_enabled=True
            with closing(Client(cjson_rw)) as c_rw:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(c_rw, acct, 'auth-bind')
                assert c_rw.accounts.GetAccount(acct.AccountRequest(binding_id='auth-bind')).available_cash == '888888'
                assert c_rw.orders.PlaceLimitOrder(_order_req(_expected(c_rw))).phase == 4
        finally:
            stop()

        # Cannot grant writes to built-in local client
        builtin_cid = next(c['client_id'] for c in identity.list_clients(pair_dir) if c['local'])
        with pytest.raises(ValueError, match='固定为只读'):
            identity.set_writes(pair_dir, builtin_cid, True)

        # Rotate & same-CSR re-issue preserve writes_enabled=True
        rw_dir = Path(rw_res['bundle_dir'])
        rw_fp_before = next(c['fingerprint'] for c in identity.list_clients(pair_dir) if c['client_id'] == rw_res['client_id'])
        rotated_pem = rw_dir / 'rotated.pem'
        identity.issue(
            pair_dir, rw_dir / 'client.csr', rotated_pem,
            binding='auth-bind', rotate=True, expected_fingerprint=rw_fp_before,
        )
        rw_after_rotate = next(c for c in identity.list_clients(pair_dir) if c['client_id'] == rw_res['client_id'])
        assert rw_after_rotate['writes_enabled'] is True

        reissued_pem = rw_dir / 'reissued.pem'
        identity.issue(pair_dir, rw_dir / 'client.csr', reissued_pem, binding='auth-bind')
        assert reissued_pem.read_bytes() == rotated_pem.read_bytes()
    finally:
        ctrl.close()


def _expected(client):
    from qmt.proxy.v1.reference_pb2 import RuntimeInfoRequest
    info = client.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=2)
    a = info.account
    return dict(source_id=info.source_id, binding_id=a.binding_id, active_trade_route=a.active_trade_route,
                route_epoch=a.route_epoch, paper_ledger_generation=a.paper_ledger_generation)


def _reconcile_baseline(client, acct_pb2, binding_id: str) -> str:
    bal = client.accounts.GetAccount(acct_pb2.AccountRequest(binding_id=binding_id))
    client.accounts.ListPositions(acct_pb2.AccountRequest(binding_id=binding_id))
    client.accounts.ListOrders(acct_pb2.AccountRequest(binding_id=binding_id))
    client.accounts.ListFills(acct_pb2.AccountRequest(binding_id=binding_id))
    return bal.available_cash


def test_cursorless_route_switch_fencing(tmp_path: Path):
    """Verify persistent 4-part baseline gating, normal restart continuity, and round-trip epoch fencing."""
    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '往返切路由熔断测试',
            'qmt': str(qmt_dir),
            'model': 'WT_EPOCH_TEST',
            'port': 18552,
            'account_id': '66008888',
            'binding_id': 'epoch-bind',
            'initial_route': 'qmt_counter',
        })
        biz_id = biz['instance_id']
        pair_dir = Path(biz['pair'])
        rw_res = ctrl.issue_client(biz_id, {'alias': '往返策略', 'writes_enabled': True})

        from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as order, reports_pb2 as report
        from sdk.python_client import Client

        # Phase 1: qmt_counter (epoch=1) emits an event cursor in trade_qmt.sqlite3
        terminal = DualMockTerminal(account_id='66008888', cash='900000')
        svc1, _, stop1 = _start_mtls_proxy(pair_dir, terminal)
        cjson1 = _pointed_client_json(Path(rw_res['client_json']), svc1._test_port, tmp_path / 'epoch1.json')
        try:
            with closing(Client(cjson1)) as client:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(client, acct, 'epoch-bind')
                cid0 = str(uuid.uuid4())
                with patch('proxy.trades.now_ms', return_value=STAMP):
                    rec0 = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(client), binding_id='epoch-bind', command_id=cid0),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=STAMP + 60000,
                        client_order_id=cid0,
                    ))
                assert rec0.phase == 4
                # Seed an event at route_epoch=1 inside trade_qmt.sqlite3 to capture an epoch=1 cursor
                with svc1.trade_lock, svc1.trade_db:
                    svc1._append('epoch-bind', {'trading_day': DAY, 'rejection': {'operation': 1, 'reason_code': 'test'}})
                stream1 = client.reports.WatchTradeReports(
                    report.WatchTradeReportsRequest(expected=_expected(client), binding_id='epoch-bind', initial=report.REPLAY_START_EARLIEST_RETAINED)
                )
                counter_epoch1_cursor = next(stream1).event.cursor
                stream1.cancel()
        finally:
            stop1()

        # Phase 2: Switch qmt_counter (1) -> local_paper (2)
        route2 = trade_route.write_route(pair_dir, 'local_paper')
        assert route2['route_epoch'] == 2

        svc2, _, stop2 = _start_mtls_proxy(pair_dir, terminal)
        cjson2 = _pointed_client_json(Path(rw_res['client_json']), svc2._test_port, tmp_path / 'epoch2.json')
        try:
            with closing(Client(cjson2)) as client:
                # Calling only GetAccount (even invalid or valid) MUST NOT clear the baseline gate!
                terminal.fail_get_account = False
                assert client.accounts.GetAccount(acct.AccountRequest(binding_id='epoch-bind')).available_cash == '1000000'
                with pytest.raises(grpc.RpcError) as exc1:
                    stream = client.reports.WatchTradeReports(
                        report.WatchTradeReportsRequest(expected=_expected(client), binding_id='epoch-bind', initial=report.REPLAY_START_EARLIEST_RETAINED)
                    )
                    next(stream)
                assert exc1.value.code() == grpc.StatusCode.OUT_OF_RANGE

                cid = str(uuid.uuid4())
                calls_before_phase2_order = list(terminal.trade_calls)
                with pytest.raises(grpc.RpcError) as exc2:
                    client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(client), binding_id='epoch-bind', command_id=cid),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=int(time.time() * 1000) + 60000,
                        client_order_id=cid,
                    ))
                assert exc2.value.code() == grpc.StatusCode.FAILED_PRECONDITION
                assert terminal.trade_calls == calls_before_phase2_order

                # Finish the remaining baseline calls (Positions, Orders, Fills)
                assert _reconcile_baseline(client, acct, 'epoch-bind') == '1000000'
                cid2 = str(uuid.uuid4())
                with patch('proxy.trades.now_ms', return_value=STAMP):
                    rec2 = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(client), binding_id='epoch-bind', command_id=cid2),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=STAMP + 60000,
                        client_order_id=cid2,
                    ))
                assert rec2.phase == 4
        finally:
            stop2()

        # Phase 2b: Restart Proxy on the SAME route_epoch=2 -> persistent reconciliation remains valid!
        svc2b, _, stop2b = _start_mtls_proxy(pair_dir, terminal)
        cjson2b = _pointed_client_json(Path(rw_res['client_json']), svc2b._test_port, tmp_path / 'epoch2b.json')
        try:
            with closing(Client(cjson2b)) as client:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(client, acct, 'epoch-bind')
                cid2b = str(uuid.uuid4())
                with patch('proxy.trades.now_ms', return_value=STAMP):
                    rec2b = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(client), binding_id='epoch-bind', command_id=cid2b),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=STAMP + 60000,
                        client_order_id=cid2b,
                    ))
                assert rec2b.phase == 4
        finally:
            stop2b()

        # Phase 3: Switch back local_paper (2) -> qmt_counter (3) (round-trip back to counter!)
        route3 = trade_route.write_route(pair_dir, 'qmt_counter')
        assert route3['route_epoch'] == 3

        svc3, _, stop3 = _start_mtls_proxy(pair_dir, terminal)
        cjson3 = _pointed_client_json(Path(rw_res['client_json']), svc3._test_port, tmp_path / 'epoch3.json')
        try:
            with closing(Client(cjson3)) as client:
                # 1. Stale epoch=1 cursor in trade_qmt.sqlite3 MUST fail with OUT_OF_RANGE!
                with pytest.raises(grpc.RpcError) as exc_stale:
                    stream_stale = client.reports.WatchTradeReports(
                        report.WatchTradeReportsRequest(expected=_expected(client), binding_id='epoch-bind', after_cursor=counter_epoch1_cursor)
                    )
                    next(stream_stale)
                assert exc_stale.value.code() == grpc.StatusCode.OUT_OF_RANGE

                # 2. Failed GetAccount (DATA_LOSS) must NOT reconcile client
                terminal.fail_get_account = True
                with pytest.raises(grpc.RpcError):
                    client.accounts.GetAccount(acct.AccountRequest(binding_id='epoch-bind'))
                terminal.fail_get_account = False

                # 3. Complete full 4-part baseline on epoch=3
                assert _reconcile_baseline(client, acct, 'epoch-bind') == '900000'

                # Repeated baseline queries on steady state MUST NOT write SQLite ledger!
                changes_before = svc3.trade_db.total_changes
                assert _reconcile_baseline(client, acct, 'epoch-bind') == '900000'
                assert svc3.trade_db.total_changes == changes_before

                # 4. Even after epoch=3 baseline reconciliation, stale epoch=1 cursor is STILL blocked!
                with pytest.raises(grpc.RpcError) as exc_old_cursor:
                    stream_old = client.reports.WatchTradeReports(
                        report.WatchTradeReportsRequest(expected=_expected(client), binding_id='epoch-bind', after_cursor=counter_epoch1_cursor)
                    )
                    next(stream_old)
                assert exc_old_cursor.value.code() == grpc.StatusCode.OUT_OF_RANGE

                # 5. Placing an order at epoch=3 now succeeds
                cid3 = str(uuid.uuid4())
                rec3 = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                    key=order.CommandKey(expected=_expected(client), binding_id='epoch-bind', command_id=cid3),
                    instrument={'stock_code': '510300.SH'},
                    side=1,
                    quantity=100,
                    limit_price='10',
                    expires_at_ms=int(time.time() * 1000) + 60000,
                    client_order_id=cid3,
                ))
                assert rec3.phase == 4
        finally:
            stop3()
    finally:
        ctrl.close()


def test_archive_time_and_gateway_isolation(tmp_path: Path):
    from manager import collection
    from manager.service import ApiError

    # 1. archive_time validation
    for bad in ('08:00', '09:30', '15:20', '25:00'):
        with pytest.raises(ValueError):
            collection.parse_archive_time(bad)
    assert collection.parse_archive_time('15:30') == ('15:30', 15, 30, 1530)
    assert collection.parse_archive_time('16:00') == ('16:00', 16, 0, 1600)

    state_root = tmp_path / 'state'
    qmt1 = tmp_path / 'qmt1'
    qmt2 = tmp_path / 'qmt2'
    qmt1.mkdir()
    qmt2.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        ctrl.create_instance({
            'role': 'collection',
            'name': '全推实例1',
            'qmt': str(qmt1),
            'model': 'WT_COL_1',
            'port': 18560,
        })
        with pytest.raises(ApiError, match='覆盖'):
            ctrl.create_instance({
                'role': 'business',
                'name': '冲突模型',
                'qmt': str(qmt1),
                'model': 'WT_COL_1',
                'port': 18562,
                'account_id': '66001111',
            })

        # Rollback on DB failure leaves NO orphan pair directory
        orphan_pair = state_root / 'instances' / 'rollback-pair-check' / 'pair'
        with patch.object(ctrl.instances, 'add_managed', side_effect=RuntimeError('db fail')):
            with pytest.raises(ApiError, match='db fail'):
                ctrl.create_instance({
                    'role': 'business',
                    'name': '回滚测试',
                    'qmt': str(qmt2),
                    'model': 'WT_ROLLBACK',
                    'port': 18563,
                    'pair': str(orphan_pair),
                    'account_id': '66002222',
                })
        assert not orphan_pair.exists()
    finally:
        ctrl.close()


def test_network_revision_roundtrip_and_agent_dict_handshake(tmp_path: Path):
    """Verify real port + SHA-256 network_revision roundtrip and dict-shaped qmt_agent_link handshake."""
    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    (qmt_dir / 'python').mkdir(parents=True)
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '网络修订测试',
            'qmt': str(qmt_dir),
            'model': 'WT_NET_TEST',
            'port': 18570,
            'account_id': '66003333',
            'binding_id': 'net-bind',
        })
        assert biz['network']['port'] == 18570
        assert isinstance(biz['network_revision'], str) and len(biz['network_revision']) == 64
        instance_id = biz['instance_id']
        pair = Path(ctrl._require_instance(instance_id)['pair'])
        frozen_client = (pair / 'client.json').read_bytes()
        paired_snippet = json.loads(ctrl.build_snippets(instance_id)['wt_online'])
        paired_config = Path(paired_snippet['client'])
        with futures.ThreadPoolExecutor(max_workers=2) as pool:
            issued = [pool.submit(ctrl.issue_client, instance_id, {'alias': 'simultaneous'}) for _ in range(2)]
            issued = [item.result() for item in issued]
        assert len({item['client_id'] for item in issued}) == len({item['bundle_dir'] for item in issued}) == 2

        change = {
            'listen': '127.0.0.1',
            'server': 'localhost',
            'port': 18571,
            'expected_revision': biz['network_revision'],
        }
        from manager import network
        real_save = network._save
        ctrl._guardian_backoff[instance_id] = (5, float('inf'))
        ctrl._guardian_ready_since[instance_id] = 1.0
        ctrl._guardian_paused_logged.add(instance_id)

        def fail_network_commit(path, data, **kwargs):
            if path.name == 'network.json':
                raise OSError('network write failed')
            return real_save(path, data, **kwargs)

        with patch.object(network, '_save', side_effect=fail_network_commit):
            with pytest.raises(ApiError, match='network write failed'):
                ctrl.save_network(instance_id, change | {'restart': True})
        configs = [paired_config] + [Path(item['client_json']) for item in issued]
        assert all(json.loads(path.read_bytes())['endpoint'].endswith(':18570') for path in configs)
        saved = ctrl.save_network(instance_id, change)
        assert saved['instance']['network']['port'] == 18571
        assert all(json.loads(path.read_bytes())['endpoint'] == 'localhost:18571' for path in configs)
        assert (pair / 'client.json').read_bytes() == frozen_client
        assert ctrl._guardian_backoff[instance_id] == (5, float('inf'))
        assert ctrl._guardian_ready_since[instance_id] == 1.0
        assert instance_id in ctrl._guardian_paused_logged

        runtime = ctrl._runtime_for_row(ctrl._require_instance(instance_id))
        with patch.object(runtime, 'restart', return_value={}) as restart:
            ctrl.save_network(instance_id, change | {'port': 18572, 'restart': True,
                                                    'expected_revision': saved['instance']['network_revision']})
        restart.assert_called_once_with()
        assert ctrl._desired_running[instance_id] is True
        assert instance_id not in ctrl._guardian_backoff
        assert instance_id not in ctrl._guardian_ready_since
        assert instance_id not in ctrl._guardian_paused_logged

        with patch.object(runtime, '_snapshot', return_value=(True, {})), patch.object(runtime, '_stop') as stop:
            with pytest.raises(ValueError, match='initial_cash'):
                runtime.switch_trade_route('local_paper', {'initial_cash': '0'})
        stop.assert_not_called()

        # Dict-shaped component status from PublicStatus must mark Agent handshake step 4 OK
        row = ctrl._require_instance(biz['instance_id'])
        (qmt_dir / 'python' / 'WT_NET_TEST.py').write_bytes((Path(row['pair']) / 'strategy.py').read_bytes())
        chk = ctrl._inspect_agent(row, {'components': {'qmt_agent_link': {'state': 'ready', 'ready': True}}})
        assert chk['steps'][3]['ok'] is True
        assert chk['steps'][3]['status_label'] == '已握手连通'
        for state, components, label in (
            ('ready', {}, '状态未知'),
            ('ready', {'qmt_agent_link': {'state': 'starting'}}, '等待握手'),
            ('ready', {'qmt_agent_link': {'state': 'faulted'}}, '握手已断开'),
            ('stopped', {'qmt_agent_link': {'state': 'ready'}}, 'Proxy 未运行'),
        ):
            chk = ctrl._inspect_agent(row, {'state': state, 'components': components})
            assert not chk['steps'][3]['ok']
            assert chk['steps'][3]['status_label'] == label
    finally:
        ctrl.close()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX creation mode')
def test_private_manager_token_is_private_before_atomic_publish(tmp_path: Path):
    from manager import runtime

    destination = tmp_path / 'manager-token.json'
    original_replace = os.replace

    def check_temp_mode(source, target):
        assert source.stat().st_mode & 0o077 == 0
        original_replace(source, target)

    old_umask = os.umask(0)
    try:
        with patch.object(runtime.os, 'replace', side_effect=check_temp_mode):
            runtime._save(destination, {'token': 'fixture'}, private=True)
    finally:
        os.umask(old_umask)
    assert json.loads(destination.read_bytes()) == {'token': 'fixture'}


def test_guardian_lock_circuit_breaker_ticket_ttl_and_launch_smoke(tmp_path: Path):
    """Verify Guardian per-instance lock, 5-failure pause, 60s ticket TTL, wakeup ticket API, and no Tk in launch."""
    from manager.service import ManagerHttpServer

    launch_text = (ADAPTER / 'distribution/launch.py').read_text(encoding='utf-8')
    assert 'tkinter' not in launch_text

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    srv = ManagerHttpServer(ctrl)
    srv.start()
    try:
        biz = ctrl.create_instance({
            'role': 'business',
            'name': 'Guardian锁测试',
            'qmt': str(qmt_dir),
            'model': 'WT_GUARD_TEST',
            'port': 18580,
            'account_id': '66004444',
        })
        biz_id = biz['instance_id']
        ctrl._desired_running[biz_id] = True
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))

        # 1. While another thread holds the instance RLock, guardian_tick MUST skip without starting
        acquired = threading.Event()
        release = threading.Event()

        def _hold_lock():
            with ctrl._inst_lock(biz_id):
                acquired.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_lock, daemon=True)
        holder.start()
        assert acquired.wait(timeout=2.0)
        try:
            with patch.object(rt, 'status', return_value={'state': 'faulted', 'pid': None}), \
                 patch.object(rt, 'start') as mock_start:
                assert ctrl.guardian_tick() == []
                assert not mock_start.called
        finally:
            release.set()
            holder.join(timeout=2.0)

        # 2. Five consecutive failures pause Guardian retries
        with patch.object(rt, 'status', return_value={'state': 'faulted', 'pid': None}), \
             patch.object(rt, 'start', side_effect=RuntimeError('port occupied')) as mock_start:
            t_mono = 1000.0
            for _ in range(7):
                t_mono += 100.0
                ctrl.guardian_tick(now_monotonic=t_mono)
            assert mock_start.call_count == ctrl.MAX_GUARDIAN_FAILURES
        boot = ctrl.bootstrap()
        biz_boot = next(i for i in boot['instances'] if i['instance_id'] == biz_id)
        assert biz_boot['guardian_paused'] is True

        # 3. Ticket TTL expiry & authenticated /api/system/ticket endpoint
        expired_ticket = srv.issue_launch_ticket(ttl_seconds=-1.0)
        code, hdrs, _ = _http_request(f'{srv.base_url}/?ticket={expired_ticket}')
        assert code == 200 and 'Set-Cookie' not in hdrs

        code2, _, body2 = _http_request(
            srv.base_url + '/api/system/ticket', method='POST',
            headers={'X-Qmt-Manager-Token': srv.token}, body={},
        )
        assert code2 == 200
        launch_url = json.loads(body2)['launch_url']
        code3, hdrs3, _ = _http_request(launch_url)
        assert code3 == 200 and 'Set-Cookie' in hdrs3

        # Wakeup helper using server-info JSON
        from manager.tray import ManagerWindow
        mgr = Manager(state_root=state_root, no_tray=True)
        info_path = mgr._server_info_path()
        info_path.write_text(json.dumps({'base_url': srv.base_url, 'token': srv.token}), encoding='utf-8')
        srv.window = ManagerWindow('QMT Proxy 多实例管理器', srv.launch_url)
        srv.window._windows = SimpleNamespace(find=lambda title: 42, activate=lambda hwnd: None)
        assert srv.window.title.encode() in _http_request(srv.base_url + '/')[2]
        with patch.object(srv.window, 'open', return_value=True) as opened:
            assert _http_request(srv.base_url + '/api/system/wake', method='POST',
                                 headers={'Cookie': hdrs3['Set-Cookie'].split(';')[0]}, body={})[0] == 403
            assert mgr._wake_existing_if_running()
            mgr.minimized = True
            assert mgr._wake_existing_if_running()
            opened.assert_called_once_with()
    finally:
        srv.close()
        ctrl.close()


def test_create_instance_preserves_existing_dir_and_syncs_public_files(tmp_path: Path):
    """Ensure failing create_instance on an existing pair never deletes it and observer profile exists eagerly."""
    from manager.service import ApiError

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        biz1 = ctrl.create_instance({
            'role': 'business',
            'name': '原实例保护',
            'qmt': str(qmt_dir),
            'model': 'WT_KEEP',
            'port': 18590,
            'account_id': '66005555',
            'binding_id': 'keep-bind',
        })
        biz1_id = biz1['instance_id']
        pair1 = Path(biz1['pair'])
        ctrl.issue_client(biz1_id, {'alias': '已有只读客户'})
        sentinel_ca_key = (pair1 / 'ca.key').read_bytes()

        # Observer profile and capabilities file MUST already exist before build_snippets is called
        obs_file = state_root / f'observer-account-{biz1_id}.json'
        cap_file = state_root / f'public-capabilities-{biz1_id}.json'
        assert obs_file.is_file()
        assert cap_file.is_file()
        obs_data = json.loads(obs_file.read_text(encoding='utf-8'))
        assert obs_data['binding_id'] == 'keep-bind'

        # GET snippets must NOT rewrite cap_file (no filesystem write side effects)
        before_mtime = cap_file.stat().st_mtime_ns
        snips = ctrl.build_snippets(biz1_id)
        assert cap_file.stat().st_mtime_ns == before_mtime
        assert str(obs_file) in snips['readonly_observer_cmd']

        # Hand-filling an existing pair directory must fail cleanly WITHOUT deleting its files
        with pytest.raises(ApiError, match='配对目录已存在'):
            ctrl.create_instance({
                'role': 'business',
                'name': '误填同路径实例',
                'qmt': str(qmt_dir),
                'model': 'WT_KEEP_2',
                'port': 18591,
                'pair': str(pair1),
                'account_id': '66005556',
            })
        assert (pair1 / 'ca.key').read_bytes() == sentinel_ca_key
        assert (pair1 / 'proxy.json').is_file()
        assert (pair1 / 'client-registry.sqlite3').is_file()
    finally:
        ctrl.close()


def test_paper_fault_and_cancel_during_report_interruption(tmp_path: Path):
    """Verify paper_fault blocks PlaceLimitOrder in local_paper while CancelOrder remains allowed if counter reports lag."""
    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        # 1. local_paper with paper_fault=True MUST reject PlaceLimitOrder
        biz_paper = ctrl.create_instance({
            'role': 'business',
            'name': '仿真故障拒绝测试',
            'qmt': str(qmt_dir),
            'model': 'WT_PFAULT',
            'port': 18592,
            'account_id': '66001112',
            'binding_id': 'pf-bind',
            'initial_route': 'local_paper',
        })
        rw_paper = ctrl.issue_client(biz_paper['instance_id'], {'alias': '仿真下单端', 'writes_enabled': True})
        term_paper = DualMockTerminal(account_id='66001112', cash='100000')
        svc_p, _, stop_p = _start_mtls_proxy(Path(biz_paper['pair']), term_paper)
        cjson_p = _pointed_client_json(Path(rw_paper['client_json']), svc_p._test_port, tmp_path / 'pf.json')
        from qmt.proxy.v1 import orders_pb2 as order
        from sdk.python_client import Client

        try:
            with patch('proxy.trades.now_ms', return_value=STAMP), closing(Client(cjson_p)) as cp:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(cp, acct, 'pf-bind')
                svc_p.paper_fault = True
                cid_pf = str(uuid.uuid4())
                with pytest.raises(grpc.RpcError) as exc_pf:
                    cp.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(cp), binding_id='pf-bind', command_id=cid_pf),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=STAMP + 60000,
                        client_order_id=cid_pf,
                    ))
                assert exc_pf.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        finally:
            stop_p()

        # 2. qmt_counter report interruption blocks PlaceLimitOrder, but CancelOrder MUST still succeed
        biz_qmt = ctrl.create_instance({
            'role': 'business',
            'name': '回报中断撤单放行',
            'qmt': str(qmt_dir),
            'model': 'WT_CANCEL_OK',
            'port': 18593,
            'account_id': '66001113',
            'binding_id': 'cancel-bind',
            'initial_route': 'qmt_counter',
        })
        rw_qmt = ctrl.issue_client(biz_qmt['instance_id'], {'alias': '实盘下单端', 'writes_enabled': True})
        term_qmt = DualMockTerminal(account_id='66001113', cash='500000')
        svc_q, _, stop_q = _start_mtls_proxy(Path(biz_qmt['pair']), term_qmt)
        cjson_q = _pointed_client_json(Path(rw_qmt['client_json']), svc_q._test_port, tmp_path / 'cq.json')
        try:
            with closing(Client(cjson_q)) as cq:
                from qmt.proxy.v1 import accounts_pb2 as acct
                _reconcile_baseline(cq, acct, 'cancel-bind')
                orig_cid = str(uuid.uuid4())
                rec1 = cq.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                    key=order.CommandKey(expected=_expected(cq), binding_id='cancel-bind', command_id=orig_cid),
                    instrument={'stock_code': '510300.SH'},
                    side=1,
                    quantity=100,
                    limit_price='10',
                    expires_at_ms=int(time.time() * 1000) + 60000,
                    client_order_id=orig_cid,
                ))
                assert rec1.phase == 4

                # Simulate report stream interruption (trade_observed stale / None)
                svc_q.trade_observed = None
                svc_q.trade_poll_wake.set()
                # Force _reports_ready() False deterministically without race against mock worker thread
                with patch.object(svc_q, '_reports_ready', return_value=False):
                    blocked_cid = str(uuid.uuid4())
                    with pytest.raises(grpc.RpcError) as exc_blocked:
                        cq.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                            key=order.CommandKey(expected=_expected(cq), binding_id='cancel-bind', command_id=blocked_cid),
                            instrument={'stock_code': '510300.SH'},
                            side=1,
                            quantity=100,
                            limit_price='10',
                            expires_at_ms=int(time.time() * 1000) + 60000,
                            client_order_id=blocked_cid,
                        ))
                    assert exc_blocked.value.code() == grpc.StatusCode.FAILED_PRECONDITION

                    # Risk-reducing CancelOrder MUST succeed even while reports are unavailable!
                    cancel_cid = str(uuid.uuid4())
                    cancel_rec = cq.orders.CancelOrder(order.CancelOrderRequest(
                        key=order.CommandKey(expected=_expected(cq), binding_id='cancel-bind', command_id=cancel_cid),
                        original_command_id=orig_cid,
                        broker_order_id='brk-cancel-1',
                        expires_at_ms=int(time.time() * 1000) + 60000,
                    ))
                    assert cancel_rec.phase == 4
                    assert cancel_rec.cancel_signal_sent is True
        finally:
            stop_q()
    finally:
        ctrl.close()


def test_guardian_crash_loop_circuit_breaker_and_route_lock(tmp_path: Path):
    from manager.service import ApiError
    from proxy.collection_archive import Dsb, publish_day

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(
        state_root,
        sdk_collector=_mock_sdk_collector,
        pair_creator=_mock_pair_creator,
    )
    try:
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '崩溃熔断与路由参数',
            'qmt': str(qmt_dir),
            'model': 'WT_CRASH_LOOP',
            'port': 18594,
            'account_id': '66006666',
            'binding_id': 'loop-bind',
            'initial_route': 'qmt_counter',
        })
        biz_id = biz['instance_id']
        biz_pair = Path(biz['pair'])

        # 1. Saving paper_broker while active route is qmt_counter MUST NOT flip mode to local_paper or touch epoch
        updated = ctrl.update_paper_broker(biz_id, {'initial_cash': '777777'})
        assert updated['route']['mode'] == 'qmt_counter'
        assert updated['route']['route_epoch'] == 1
        assert updated['route']['paper_broker']['initial_cash'] == '777777'

        # Corrupted trade_route.json must raise instead of silently resetting route_epoch
        rf = trade_route.route_file(biz_pair)
        saved_route_bytes = rf.read_bytes()
        rf.write_text('{bad-json', encoding='utf-8')
        with pytest.raises((ValueError, json.JSONDecodeError)):
            trade_route.write_route(biz_pair, 'local_paper')
        rf.write_bytes(saved_route_bytes)

        # 2. Rotating writable cert via manager without binding_id MUST keep old binding and writes_enabled=True
        rw_res = ctrl.issue_client(biz_id, {'alias': '可写轮换', 'writes_enabled': True})
        cid = rw_res['client_id']
        assert json.loads(ctrl.build_snippets(biz_id, cid)['wt_online'])['client'] == rw_res['client_json']
        new_dir = Path(rw_res['bundle_dir']).with_name('rotation')
        new_csr = identity.initialize(new_dir, reuse_id=cid)
        new_pem = new_dir / 'client.pem'
        rotated = ctrl.rotate_client(biz_id, {
            'csr_path': str(new_csr),
            'destination': str(new_pem),
        })
        rot_row = next(c for c in rotated['instance']['clients'] if c['client_id'] == cid)
        assert rot_row['bindings'] == ['loop-bind']
        assert rot_row['writes_enabled'] is True
        assert not rot_row['has_bundle']
        assert json.loads(ctrl.build_snippets(biz_id, cid)['wt_online'])['client'] == '<path-to-client.json>'
        new_config = identity.activate(new_dir, new_pem, biz_pair / 'ca.pem', rotated['server'], rotated['port'])
        assert json.loads(ctrl.build_snippets(biz_id, cid)['wt_online'])['client'] == str(new_config)

        # 3. Guardian post-start crash-loop (start succeeds returning 'starting', then crashes back to faulted)
        ctrl._desired_running[biz_id] = True
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))
        with patch.object(rt, 'status', return_value={'state': 'faulted', 'pid': None}), \
             patch.object(rt, 'start', return_value={'state': 'starting', 'pid': 4321}) as mock_start:
            t_mono = 2000.0
            for _ in range(8):
                t_mono += 100.0
                ctrl.guardian_tick(now_monotonic=t_mono)
            assert mock_start.call_count == ctrl.MAX_GUARDIAN_FAILURES
        boot = ctrl.bootstrap()
        biz_boot = next(i for i in boot['instances'] if i['instance_id'] == biz_id)
        assert biz_boot['guardian_paused'] is True

        # 5. publish_day stops cleanly at symbol boundary when should_stop becomes True
        staging = tmp_path / 'pub-stage'
        published = tmp_path / 'pub-hist'
        staging.mkdir(parents=True)
        (staging / 'marker.ini').write_text(f'[markers]\nSD0930 = {DAY}\n', encoding='ascii')
        published.mkdir(parents=True)

        class _FakeCodec:
            def read(self, path):
                return []

            def publish(self, path, rows, period):
                return None

        class _FakeSource:
            def __init__(self):
                self.calls = 0

            def query(self, *args, **kwargs):
                self.calls += 1
                raise OSError('mock stop trigger')

        src = _FakeSource()
        receipt = publish_day(
            _FakeCodec(), src, staging, published, DAY, ['510300.SH', '600000.SH'],
            should_stop=lambda: src.calls >= 1,
        )
        assert receipt['state'] == 'pending'
        assert src.calls <= 4  # stopped before scanning the second symbol
    finally:
        ctrl.close()


def test_concurrent_create_two_phase_route_switch_and_simulation_env_label(tmp_path: Path):
    """Cover concurrent create_instance safety, two-phase route switch failure fencing, and effective env tag."""
    from manager.service import ApiError

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()

    gate_entered = threading.Event()
    gate_release = threading.Event()

    def _slow_pair_creator(**kwargs):
        if kwargs['listen'] == '127.0.0.1' and not gate_entered.is_set():
            gate_entered.set()
            gate_release.wait(timeout=3.0)
        return _mock_pair_creator(**kwargs)

    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_slow_pair_creator)
    try:
        target_pair = tmp_path / 'shared-race' / 'pair'
        results = []
        errors = []

        def _worker(model_name: str, port_num: int):
            try:
                res = ctrl.create_instance({
                    'role': 'business',
                    'name': f'并发实例-{model_name}',
                    'qmt': str(qmt_dir),
                    'model': model_name,
                    'port': port_num,
                    'pair': str(target_pair),
                    'account_id': '66007777',
                    'binding_id': 'race-bind',
                    'environment': 'live',
                    'initial_route': 'local_paper',
                })
                results.append(res)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=('WT_RACE_1', 18601))
        t2 = threading.Thread(target=_worker, args=('WT_RACE_2', 18602))
        t1.start()
        assert gate_entered.wait(timeout=2.0)
        t2.start()
        time.sleep(0.05)
        gate_release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert len(results) == 1
        assert len(errors) == 1 and isinstance(errors[0], ApiError)
        biz = results[0]
        biz_id = biz['instance_id']
        assert (target_pair / 'ca.key').is_file()
        assert (target_pair / 'proxy.json').is_file()

        # Also verify filesystem-level claim lock blocks an unserialized caller without deleting existing files
        claim_file = target_pair.parent / f'.creating-{target_pair.name}.lock'
        claim_file.write_text('busy', encoding='utf-8')
        other_pair = tmp_path / 'shared-race' / 'other-pair'
        other_claim = other_pair.parent / f'.creating-{other_pair.name}.lock'
        other_claim.write_text('busy', encoding='utf-8')
        try:
            with pytest.raises(ApiError, match='正在使用配对目录'):
                ctrl.create_instance({
                    'role': 'business',
                    'name': '占锁冲突',
                    'qmt': str(qmt_dir),
                    'model': 'WT_LOCK_OTHER',
                    'port': 18603,
                    'pair': str(other_pair),
                    'account_id': '66007778',
                })
        finally:
            claim_file.unlink(missing_ok=True)
            other_claim.unlink(missing_ok=True)

        # 2. Effective account_environment: local_paper MUST report 'simulation', and cmd references account_monitor.py
        obs_file = state_root / f'observer-account-{biz_id}.json'
        assert json.loads(obs_file.read_text(encoding='utf-8'))['account_environment'] == 'simulation'
        snips_paper = ctrl.build_snippets(biz_id)
        assert json.loads(snips_paper['readonly_observer'])['account_environment'] == 'simulation'
        assert 'account_monitor.py' in snips_paper['readonly_observer_cmd']

        # 3. Two-phase route switch failure: simulate active -> stop OK -> new _start() timeout!
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))
        ctrl._desired_running[biz_id] = True
        with patch.object(rt, '_snapshot', side_effect=[
            (True, {'generation': 'gen-old', 'state': 'ready', 'pid': 12345}),
            (False, {}),
        ]), patch.object(rt, '_stop', return_value={'generation': 'gen-old', 'state': 'ready', 'pid': 12345}), \
                patch.object(rt, '_start', side_effect=TimeoutError('Proxy 尚未确认启动')):
            with pytest.raises(ApiError, match='Proxy 尚未确认启动'):
                ctrl.switch_trade_route(biz_id, {'mode': 'qmt_counter'})

        # Committed mode on disk MUST STILL be 'local_paper', switch_state == 'failed', Guardian & start blocked!
        r_failed = trade_route.read_route(target_pair)
        assert r_failed['mode'] == 'local_paper'
        assert r_failed['pending_mode'] == 'qmt_counter'
        assert r_failed['switch_state'] == 'failed'
        assert ctrl._desired_running[biz_id] is False

        with patch.object(rt, 'status', return_value={'state': 'stopped', 'pid': None}), \
             patch.object(rt, '_start') as mock_rt_start:
            assert ctrl.guardian_tick() == []
            assert not mock_rt_start.called
            with pytest.raises(ApiError, match='路由切换未确认'):
                ctrl.start_proxy(biz_id)

        # TradeServices itself MUST also refuse to initialize when switch_state == 'failed'
        proxy_cfg = json.loads((target_pair / 'proxy.json').read_bytes())
        svc_guard = TradeServices.__new__(TradeServices)
        svc_guard.cfg = dict(MARKET_DEFAULTS, **proxy_cfg)
        with pytest.raises(RuntimeError, match='failed and is unconfirmed'):
            svc_guard.init_trades(target_pair)

        # Re-confirming switch to qmt_counter when stopped succeeds and updates observer environment to 'live'!
        res_ok = ctrl.switch_trade_route(biz_id, {'mode': 'qmt_counter'})
        assert res_ok['switch']['route']['mode'] == 'qmt_counter'
        assert res_ok['switch']['route']['switch_state'] == 'committed'
        assert json.loads(obs_file.read_text(encoding='utf-8'))['account_environment'] == 'live'
    finally:
        ctrl.close()


def test_route_ready_confirmation_running_account_monitor_and_create_db_rollback(tmp_path: Path):
    """Cover ready+route switch gating, orphaned switching fence, live account_monitor tracking, and late create DB rollback."""
    import subprocess
    from manager.service import ApiError

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        # 1. Late failure after add_managed MUST roll back DB registration so retry with identical args succeeds
        target_pair = tmp_path / 'rollback-pair' / 'pair'
        with patch.object(ctrl, '_sync_instance_public_files', side_effect=OSError('disk full')):
            with pytest.raises(ApiError, match='disk full'):
                ctrl.create_instance({
                    'role': 'business',
                    'name': '回滚测试实例',
                    'qmt': str(qmt_dir),
                    'model': 'WT_ROLLBACK',
                    'port': 18611,
                    'pair': str(target_pair),
                    'account_id': '66001122',
                    'binding_id': 'rb-bind',
                    'environment': 'live',
                    'initial_route': 'local_paper',
                })
        assert ctrl.instances.list_managed() == []
        assert not target_pair.exists()

        # Immediately retrying with identical name/qmt/model/port/pair succeeds!
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '回滚测试实例',
            'qmt': str(qmt_dir),
            'model': 'WT_ROLLBACK',
            'port': 18611,
            'pair': str(target_pair),
            'account_id': '66001122',
            'binding_id': 'rb-bind',
            'environment': 'live',
            'initial_route': 'local_paper',
        })
        biz_id = biz['instance_id']
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))

        # 2. If new process only reaches 'starting' (never 'ready' + active_trade_route==mode), switch MUST NOT commit
        with patch.object(rt, '_snapshot', side_effect=[
            (True, {'generation': 'old-gen', 'state': 'ready', 'pid': 11111}),
            (False, {}),
        ]), patch.object(rt, '_stop', return_value={'generation': 'old-gen', 'state': 'ready', 'pid': 11111}), \
                patch.object(rt, '_start', return_value={'generation': 'new-gen', 'state': 'starting', 'pid': 22222, 'active_trade_route': None}):
            with pytest.raises(ApiError, match='尚未就绪确认目标路由'):
                ctrl.switch_trade_route(biz_id, {'mode': 'qmt_counter'})
        st_after_starting = trade_route.read_route(target_pair)
        assert st_after_starting['mode'] == 'local_paper'
        assert st_after_starting['switch_state'] == 'failed'

        # Reset back to clean committed local_paper before testing orphaned 'switching' state
        trade_route.write_route(target_pair, 'local_paper')

        # 3. Orphaned 'switching' state (e.g. manager exited mid-switch) MUST be fenced on normal start/Guardian/TradeServices
        orphan = trade_route.begin_switch(target_pair, 'qmt_counter', pending_generation='orphan-gen-99')
        assert orphan['switch_state'] == 'switching'
        assert orphan['mode'] == 'local_paper'
        profile = json.loads((target_pair / 'proxy.json').read_bytes())['channel']['profile']
        # Without matching active_generation, ledger_db_path MUST stay on committed 'local_paper'
        assert trade_route.ledger_db_path(target_pair, profile)[1] == 'local_paper'
        assert trade_route.ledger_db_path(target_pair, profile, active_generation='orphan-gen-99')[1] == 'qmt_counter'

        ctrl._desired_running[biz_id] = True
        with patch.object(rt, 'status', return_value={'state': 'stopped', 'pid': None}), \
             patch.object(rt, '_start') as mock_rt_start:
            assert ctrl.guardian_tick() == []
            assert not mock_rt_start.called
            with pytest.raises(ApiError, match='路由切换未确认'):
                ctrl.start_proxy(biz_id)

        proxy_cfg = json.loads((target_pair / 'proxy.json').read_bytes())
        svc_orphan = TradeServices.__new__(TradeServices)
        svc_orphan.cfg = dict(MARKET_DEFAULTS, **proxy_cfg)
        svc_orphan.run_generation = 'other-gen-1'
        with pytest.raises(RuntimeError, match='interrupted before confirmation'):
            svc_orphan.init_trades(target_pair)

        # Only when _start confirms state=='ready' AND active_trade_route=='qmt_counter' does switch commit!
        def _confirm_ready(*, generation=None, require_ready=False, expected_route=None, manifest_digest=None):
            assert require_ready is True and expected_route == 'qmt_counter'
            return {'generation': generation, 'state': 'ready', 'pid': 33333, 'active_trade_route': 'qmt_counter'}

        with patch.object(rt, '_snapshot', side_effect=[
            (True, {'generation': 'old-gen-2', 'state': 'ready', 'pid': 11112}),
            (False, {}),
        ]), patch.object(rt, '_stop', return_value={'generation': 'old-gen-2', 'state': 'ready', 'pid': 11112}), \
                patch.object(rt, '_start', side_effect=_confirm_ready):
            committed = ctrl.switch_trade_route(biz_id, {'mode': 'qmt_counter'})
        assert committed['switch']['route']['mode'] == 'qmt_counter'
        assert committed['switch']['route']['switch_state'] == 'committed'
        assert committed['switch']['route']['pending_generation'] is None

        # 4. Running account_monitor.py tracks live route switch without restart & discards cross-route rounds
        from examples import account_monitor
        from qmt.proxy.v1 import accounts_pb2 as acct

        class _MixedStub:
            def __init__(self):
                self.calls = 0

            def _make(self, op_env: str, op_epoch: int, method: str):
                obs = acct.AccountObservation(
                    binding_id='rb-bind',
                    trading_day=DAY,
                    source_id='offline',
                    observed_at_ms=int(time.time() * 1000) - 10,
                    account_environment=op_env,
                    route_epoch=op_epoch,
                )
                if method == 'GetAccount':
                    return acct.AccountBalance(observation=obs, total_assets='100', available_cash='100')
                info = acct.AccountPageInfo(observation=obs)
                if method == 'ListPositions':
                    return acct.PositionPage(info=info)
                if method == 'ListOrders':
                    return acct.OrderPage(info=info)
                return acct.FillPage(info=info)

            def GetAccount(self, req, timeout=1.0):
                return self._make('simulation', 1, 'GetAccount')

            def ListPositions(self, req, timeout=1.0):
                return self._make('live', 2, 'ListPositions')

            def ListOrders(self, req, timeout=1.0):
                return self._make('live', 2, 'ListOrders')

            def ListFills(self, req, timeout=1.0):
                return self._make('live', 2, 'ListFills')

        _, mixed_routes, _, _ = account_monitor._collect_round(
            _MixedStub(), acct, 'rb-bind', 'offline', 1.0, grpc.RpcError
        )
        assert mixed_routes == {('simulation', 1), ('live', 2)}

        # Real running subprocess test: start on local_paper (simulation), then swap to qmt_counter (live) on same port!
        trade_route.write_route(target_pair, 'local_paper')
        terminal = DualMockTerminal(account_id='66001122', cash='750000', observed_ms=int(time.time() * 1000) - 50)
        svc1, cjson_ro1, stop1 = _start_mtls_proxy(target_pair, terminal)
        shared_port = svc1._test_port
        snapshot_out = tmp_path / 'live-account-snapshot.json'
        # Intentionally pass a STATIC remote observer profile claiming 'live' to prove runtime observation overrides it!
        remote_profile = tmp_path / 'static-observer-profile.json'
        remote_profile.write_text(json.dumps({
            'binding_id': 'rb-bind',
            'source_id': proxy_cfg['source_id'],
            'account_environment': 'live',
        }), encoding='utf-8')
        monitor_proc = subprocess.Popen(
            [
                sys.executable, '-B', str(ROOT / 'src/QmtAdapters/examples/account_monitor.py'),
                '--standalone', '--interval', '0.15',
                '--stubs', str(target_pair / 'sdk'),
                '--account-profile', str(remote_profile),
                '--client', str(cjson_ro1),
                '--output', str(snapshot_out),
            ],
            stdin=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 8.0
            first_snap = None
            while time.monotonic() < deadline:
                if snapshot_out.is_file():
                    try:
                        cand = json.loads(snapshot_out.read_text(encoding='utf-8'))
                        if 'error' not in cand['groups']['account']:
                            first_snap = cand
                            break
                    except Exception:
                        pass
                time.sleep(0.05)
            assert first_snap is not None
            assert first_snap['environment'] == 'simulation'
            rev1 = first_snap['revision']

            # Now stop local_paper Proxy and restart as qmt_counter on the exact same port while account_monitor keeps running
            stop1()
            trade_route.write_route(target_pair, 'qmt_counter')
            svc2, _, stop2 = _start_mtls_proxy(target_pair, terminal, port=shared_port)
            try:
                deadline2 = time.monotonic() + 8.0
                second_snap = None
                while time.monotonic() < deadline2:
                    cand2 = json.loads(snapshot_out.read_text(encoding='utf-8'))
                    if cand2['revision'] > rev1 and 'error' not in cand2['groups']['account'] and cand2['environment'] == 'live':
                        second_snap = cand2
                        break
                    time.sleep(0.05)
                assert second_snap is not None
                assert second_snap['environment'] == 'live'
                assert second_snap['scope'] != first_snap['scope']
            finally:
                stop2()
        finally:
            monitor_proc.terminate()
            monitor_proc.wait(timeout=5)
    finally:
        ctrl.close()


def test_proxy_write_locked_until_route_committed_startup_convergence_and_existing_collection_json(tmp_path: Path):
    """Cover write gating until route commit, commit failure stop, startup switching convergence, and existing collection.json guard."""
    from manager.service import ApiError

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        # 1. Proxy booted under switching MUST reject PlaceLimitOrder even after baseline until commit_switch succeeds
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '提交门禁与自愈测试',
            'qmt': str(qmt_dir),
            'model': 'WT_COMMIT_GATE',
            'port': 18621,
            'account_id': '66003344',
            'binding_id': 'commit-bind',
            'environment': 'live',
            'initial_route': 'local_paper',
        })
        biz_id = biz['instance_id']
        pair_dir = Path(biz['pair'])
        rw_res = ctrl.issue_client(biz_id, {'alias': '实盘写入端', 'writes_enabled': True})

        pending_gen = 'gen-live-42'
        sw = trade_route.begin_switch(pair_dir, 'qmt_counter', pending_generation=pending_gen)
        assert sw['switch_state'] == 'switching' and sw['route_epoch'] == 2

        terminal = DualMockTerminal(account_id='66003344', cash='600000')
        svc, _, stop = _start_mtls_proxy(pair_dir, terminal, run_generation=pending_gen)
        cjson = _pointed_client_json(Path(rw_res['client_json']), svc._test_port, tmp_path / 'commit-rw.json')
        from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as order
        from sdk.python_client import Client

        try:
            with closing(Client(cjson)) as client:
                assert _reconcile_baseline(client, acct, 'commit-bind') == '600000'

                # Before commit_switch lands on disk, PlaceLimitOrder MUST be blocked with FAILED_PRECONDITION!
                cid_blocked = str(uuid.uuid4())
                with pytest.raises(grpc.RpcError) as exc_uncommitted:
                    client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                        key=order.CommandKey(expected=_expected(client), binding_id='commit-bind', command_id=cid_blocked),
                        instrument={'stock_code': '510300.SH'},
                        side=1,
                        quantity=100,
                        limit_price='10',
                        expires_at_ms=int(time.time() * 1000) + 60000,
                        client_order_id=cid_blocked,
                    ))
                assert exc_uncommitted.value.code() == grpc.StatusCode.FAILED_PRECONDITION
                assert 'PlaceLimitOrder' not in terminal.trade_calls

                # Once commit_switch succeeds for this exact generation, the SAME running Proxy allows orders!
                committed = trade_route.commit_switch(pair_dir)
                assert committed['committed_generation'] == pending_gen
                cid_ok = str(uuid.uuid4())
                rec_ok = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                    key=order.CommandKey(expected=_expected(client), binding_id='commit-bind', command_id=cid_ok),
                    instrument={'stock_code': '510300.SH'},
                    side=1,
                    quantity=100,
                    limit_price='10',
                    expires_at_ms=int(time.time() * 1000) + 60000,
                    client_order_id=cid_ok,
                ))
                assert rec_ok.phase == 4
        finally:
            stop()

        # 2. If commit_switch fails on disk during switch_trade_route, runtime stops child and re-raises
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))
        with patch.object(rt, '_snapshot', side_effect=[
            (True, {'generation': 'old-g', 'state': 'ready', 'pid': 111}),
            (False, {}),
        ]), patch.object(rt, '_stop', return_value={'generation': 'old-g', 'state': 'ready', 'pid': 111}) as mock_stop, \
                patch.object(rt, '_start', side_effect=lambda *, generation=None, **kw: {
                    'generation': generation, 'state': 'ready', 'pid': 222, 'active_trade_route': 'local_paper',
                }), \
                patch('proxy.trade_route.commit_switch', side_effect=OSError('disk readonly')):
            with pytest.raises(ApiError, match='disk readonly'):
                ctrl.switch_trade_route(biz_id, {'mode': 'local_paper'})
            assert mock_stop.call_count >= 2  # initial stop + cleanup stop of newly spawned gen

        # 3. ManagerController startup self-heals orphaned switching state
        trade_route.write_route(pair_dir, 'local_paper')
        trade_route.begin_switch(pair_dir, 'qmt_counter', pending_generation='orphan-dead-gen')
        ctrl2 = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
        ctrl2.close()
        assert trade_route.read_route(pair_dir)['switch_state'] == 'failed'

        # And if the pending generation actually became ready matching target route, startup auto-commits it
        trade_route.write_route(pair_dir, 'local_paper')
        trade_route.begin_switch(pair_dir, 'qmt_counter', pending_generation='ready-gen-99')
        with patch('manager.runtime.ProxyRuntime.status', return_value={
            'state': 'ready', 'pid': 55555, 'generation': 'ready-gen-99',
            'active_trade_route': 'qmt_counter', 'components': {}, 'log_file': '', 'public_dir': '',
        }):
            ctrl3 = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
            try:
                healed = trade_route.read_route(pair_dir)
                assert healed['switch_state'] == 'committed'
                assert healed['mode'] == 'qmt_counter'
                assert healed['committed_generation'] == 'ready-gen-99'
            finally:
                ctrl3.close()

        # 4. Pre-existing collection.json in storage_root MUST NOT be overwritten or deleted on failed create
        pre_storage = tmp_path / 'existing-col-storage'
        pre_storage.mkdir()
        sentinel_file = pre_storage / 'collection.json'
        sentinel_file.write_text('{"sentinel": "keep-me"}\n', encoding='utf-8')
        with pytest.raises(ApiError, match='观衡管理器'):
            ctrl.create_instance({
                'role': 'collection',
                'name': '禁止覆盖旧配置',
                'qmt': str(qmt_dir),
                'model': 'WT_COL_SAFE',
                'port': 18622,
                'storage_root': str(pre_storage),
            })
        assert sentinel_file.read_text(encoding='utf-8') == '{"sentinel": "keep-me"}\n'
    finally:
        ctrl.close()


def test_switch_public_sync_failure_nonfatal(tmp_path: Path):
    from manager.service import ManagerHttpServer

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    srv = ManagerHttpServer(ctrl, port=0)
    srv.start()
    try:
        headers = {'X-Qmt-Manager-Token': srv.token}

        # 1. Business instance + real HTTP POST /trade-route where _sync_instance_public_files fails AFTER commit
        biz = ctrl.create_instance({
            'role': 'business',
            'name': '切换告警隔离测试',
            'qmt': str(qmt_dir),
            'model': 'WT_SYNC_WARN',
            'port': 18631,
            'account_id': '66004455',
            'binding_id': 'sync-bind',
            'environment': 'live',
            'initial_route': 'local_paper',
        })
        biz_id = biz['instance_id']
        pair_dir = Path(biz['pair'])
        rw_res = ctrl.issue_client(biz_id, {'alias': '柜台执行端', 'writes_enabled': True})

        terminal = DualMockTerminal(account_id='66004455', cash='700000')
        live_svc_holder = {}
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))

        def _fake_start(*, generation=None, require_ready=False, expected_route=None, manifest_digest=None):
            gen = generation or 'gen-sync-live'
            svc, _, stop = _start_mtls_proxy(pair_dir, terminal, run_generation=gen)
            live_svc_holder['svc'] = svc
            live_svc_holder['stop'] = stop
            live_svc_holder['port'] = svc._test_port
            return {
                'state': 'ready',
                'pid': 66778,
                'generation': gen,
                'active_trade_route': 'local_paper' if svc.paper is not None else 'qmt_counter',
                'components': {},
                'log_file': '',
                'public_dir': '',
            }

        try:
            with patch.object(rt, '_snapshot', side_effect=[
                (True, {'generation': 'gen-sync-old', 'state': 'ready', 'pid': 66777}),
                (False, {}),
            ]), patch.object(rt, '_stop', return_value={'generation': 'gen-sync-old', 'state': 'ready', 'pid': 66777}), \
                    patch.object(rt, '_start', side_effect=_fake_start), \
                    patch.object(ctrl, '_sync_instance_public_files', side_effect=OSError('observer profile disk full')):
                status_code, _, raw = _http_request(
                    f'{srv.base_url}/api/instances/{biz_id}/trade-route',
                    method='POST', headers=headers, body={'mode': 'qmt_counter'},
                )
            assert status_code == 200
            body = json.loads(raw.decode('utf-8'))
            assert body['effective_route'] == 'qmt_counter'
            assert body['switch']['route']['mode'] == 'qmt_counter'
            assert body['switch']['route']['switch_state'] == 'committed'
            assert body['instance']['trade_route']['mode'] == 'qmt_counter'
            assert body['sync_warning'] and 'observer profile disk full' in body['sync_warning']
            assert len(body['warnings']) == 1

            # Verify live Proxy accepted counter order after switch despite sync_warning
            from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as order
            from sdk.python_client import Client
            cjson = _pointed_client_json(Path(rw_res['client_json']), live_svc_holder['port'], tmp_path / 'sync-rw.json')
            with closing(Client(cjson)) as client:
                assert _reconcile_baseline(client, acct, 'sync-bind') == '700000'
                cid = str(uuid.uuid4())
                rec = client.orders.PlaceLimitOrder(order.PlaceLimitOrderRequest(
                    key=order.CommandKey(expected=_expected(client), binding_id='sync-bind', command_id=cid),
                    instrument={'stock_code': '510300.SH'},
                    side=1,
                    quantity=100,
                    limit_price='10',
                    expires_at_ms=int(time.time() * 1000) + 60000,
                    client_order_id=cid,
                ))
                assert rec.phase == 4
            assert 'PlaceLimitOrder' in terminal.trade_calls
        finally:
            if 'stop' in live_svc_holder:
                live_svc_holder['stop']()

    finally:
        srv.close()
        ctrl.close()


def test_runtime_ready_timeout_failure_lock_release_events_and_preferences(tmp_path: Path):
    """Cover 30s ready timeout, failed-switch child lock-release wait, startup auto-commit events, and close_behavior removal."""
    from manager.runtime import ProxyRuntime
    from manager.service import ApiError

    assert ProxyRuntime.START_TIMEOUT_SECONDS == 10.0
    assert ProxyRuntime.START_READY_TIMEOUT_SECONDS == 30.0
    assert ProxyRuntime.FAILED_SWITCH_RELEASE_SECONDS == 5.0

    state_root = tmp_path / 'state'
    qmt_dir = tmp_path / 'qmt'
    qmt_dir.mkdir()
    ctrl = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        # 1. close_behavior removed from get_preferences() and ignored smoothly in save_preferences()
        prefs0 = ctrl.instances.get_preferences()
        assert 'close_behavior' not in prefs0
        prefs1 = ctrl.instances.save_preferences({'theme': 'dark', 'close_behavior': 'invalid_ignored'})
        assert prefs1 == {'theme': 'dark', 'default_qmt_dir': prefs0['default_qmt_dir']}

        biz = ctrl.create_instance({
            'role': 'business',
            'name': '超时与运维事件测试',
            'qmt': str(qmt_dir),
            'model': 'WT_TIMEOUT_TEST',
            'port': 18641,
            'account_id': '66005566',
            'binding_id': 'timeout-bind',
            'environment': 'live',
            'initial_route': 'local_paper',
        })
        biz_id = biz['instance_id']
        pair_dir = Path(biz['pair'])
        rt = ctrl._runtime_for_row(ctrl._require_instance(biz_id))

        # 2. _start(require_ready=True) uses relaxed timeout budget and times out cleanly when never ready
        class _DummyProc:
            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        with patch.object(rt, '_spawn', return_value=_DummyProc()), \
             patch.object(rt, 'status', return_value={
                 'state': 'starting', 'pid': 77001, 'generation': 'gen-slow', 'active_trade_route': None,
                 'components': {}, 'log_file': '', 'public_dir': '',
             }):
            with pytest.raises(TimeoutError, match='尚未就绪确认目标路由'):
                rt._start(generation='gen-slow', require_ready=True, expected_route='qmt_counter', timeout_seconds=0.12)
        rt.last_child = None

        # 3. switch_trade_route failure polls _snapshot() briefly until launcher child's real Proxy releases lock
        seen_snaps = []

        def _snap_seq():
            idx = len(seen_snaps)
            seen_snaps.append(idx)
            if idx == 0:
                return (True, {'generation': 'gen-old', 'state': 'ready', 'pid': 77010})
            if idx == 1:
                return (False, {})
            # Inside except handler: still locked once for pending_gen, then released!
            if idx <= 3:
                return (True, {'generation': rt._pending_test_gen, 'state': 'stopping', 'pid': 77011})
            return (False, {})

        orig_begin = trade_route.begin_switch

        def _capture_begin(p, mode, **kw):
            rt._pending_test_gen = kw.get('pending_generation')
            return orig_begin(p, mode, **kw)

        with patch('proxy.trade_route.begin_switch', side_effect=_capture_begin), \
             patch.object(rt, '_snapshot', side_effect=_snap_seq), \
             patch.object(rt, '_stop', return_value={'generation': 'gen-old', 'state': 'ready', 'pid': 77010}), \
             patch.object(rt, '_start', side_effect=TimeoutError('Proxy 尚未就绪确认目标路由')):
            rt.FAILED_SWITCH_RELEASE_SECONDS = 2.0
            with pytest.raises(ApiError, match='尚未就绪确认目标路由'):
                ctrl.switch_trade_route(biz_id, {'mode': 'qmt_counter'})
        assert len(seen_snaps) >= 5  # confirmed failure path waited for release before returning

        # 4. Startup route reconciliation records guardian events for both interrupted & auto-committed cases
        trade_route.write_route(pair_dir, 'local_paper')
        trade_route.begin_switch(pair_dir, 'qmt_counter', pending_generation='orphan-dead')
        ctrl_int = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
        try:
            evs_int = ctrl_int.bootstrap()['guardian']['events']
            assert any(ev['instance_id'] == biz_id and ev['event'] == 'route_switch_interrupted' for ev in evs_int)
        finally:
            ctrl_int.close()

        trade_route.write_route(pair_dir, 'local_paper')
        trade_route.begin_switch(pair_dir, 'qmt_counter', pending_generation='ready-gen-auto')
        with patch('manager.runtime.ProxyRuntime.status', return_value={
            'state': 'ready', 'pid': 77020, 'generation': 'ready-gen-auto',
            'active_trade_route': 'qmt_counter', 'components': {}, 'log_file': '', 'public_dir': '',
        }):
            ctrl_auto = ManagerController(state_root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
            try:
                evs_auto = ctrl_auto.bootstrap()['guardian']['events']
                assert any(ev['instance_id'] == biz_id and ev['event'] == 'route_auto_committed' for ev in evs_auto)
            finally:
                ctrl_auto.close()
    finally:
        ctrl.close()


def test_frontend_action_sync(tmp_path: Path):
    import shutil
    import subprocess
    # 2. Frontend app.js test via Node: if POST /trade-route succeeds (200) then GET /api/bootstrap fails (500),
    # UI MUST immediately reflect the returned qmt_counter route AND toast the refresh error separately.
    node_bin = shutil.which('node')
    assert node_bin, 'node executable is required for Web UI verification'
    app_js_path = ROOT / 'src' / 'QmtAdapters' / 'manager' / 'web' / 'app.js'
    node_driver = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

class FakeClassList {
  constructor() { this._set = new Set(); }
  add(...names) { names.forEach((n) => n && this._set.add(n)); }
  remove(...names) { names.forEach((n) => this._set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) this._set.delete(name); else this._set.add(name);
    } else if (force) {
      this._set.add(name);
    } else {
      this._set.delete(name);
    }
  }
  contains(name) { return this._set.has(name); }
}

class FakeElement {
  constructor(tag = 'div', id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.textContent = '';
    this._innerHTML = '';
    this.className = '';
    this.classList = new FakeClassList();
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.title = '';
    this.attributes = {};
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] || null; }
  addEventListener(ev, fn) {
    (this.listeners[ev] = this.listeners[ev] || []).push(fn);
  }
  appendChild(child) { this.children.push(child); return child; }
  remove() { this.removed = true; }
  closest() { return null; }
  contains() { return false; }
  querySelectorAll() { return []; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v); }
  async click() {
    const fns = this.listeners.click || [];
    for (const fn of fns) {
      await fn({ stopPropagation() {}, target: this, currentTarget: this });
    }
  }
}

const byId = new Map();
function getEl(id, tag = 'div') {
  if (!byId.has(id)) byId.set(id, new FakeElement(tag, id));
  return byId.get(id);
}

for (const id of [
  'state-root-label', 'guardian-pill', 'guardian-summary', 'instance-list',
  'empty-state', 'instance-detail', 'inst-name', 'inst-role-pill',
  'inst-state-pill', 'inst-route-pill', 'inst-meta-line', 'tab-domain-label',
  'btn-proxy-start', 'btn-proxy-restart', 'btn-proxy-stop', 'btn-menu-remove-inst',
  'tab-content', 'toast-box', 'modal-title', 'modal-body', 'modal-footer',
  'modal-backdrop', 'modal-close', 'btn-new-instance', 'btn-open-wizard-empty',
  'btn-empty-create', 'btn-refresh', 'btn-global-settings', 'btn-shutdown',
  'btn-hero-menu', 'hero-menu-dropdown', 'btn-menu-rename-inst'
]) {
  getEl(id);
}
getEl('modal-backdrop').classList.add('hidden');
getEl('hero-menu-dropdown').classList.add('hidden');

const tabBtnDomain = new FakeElement('button');
tabBtnDomain.dataset = { tab: 'domain' };
const tabBtnNetwork = new FakeElement('button');
tabBtnNetwork.dataset = { tab: 'network' };
const tabButtons = [tabBtnDomain, tabBtnNetwork];

const switchBtnCounter = new FakeElement('button');
switchBtnCounter.dataset = { switchRoute: 'qmt_counter' };

for (const pid of ['pb-initial-cash', 'pb-commission', 'pb-min-fee', 'pb-sell-tax', 'pb-t0-etfs']) {
  const input = getEl(pid, 'input');
  input.value = pid === 'pb-t0-etfs' ? '' : '100';
}
getEl('btn-save-paper', 'button');
getEl('btn-reset-paper', 'button');

const baseInst = {
  instance_id: 'biz-ui-1',
  role: 'business',
  name: 'UI路由刷新测试',
  pair: '/tmp/pair',
  qmt: 'C:\\qmt',
  model: 'WT_UI',
  manifest_ok: true,
  network: { listen: '127.0.0.1', server: 'localhost', port: 18443 },
  runtime: { state: 'ready', pid: 43210, active_trade_route: 'local_paper', components: {} },
  trade_route: {
    mode: 'local_paper',
    switch_state: 'committed',
    active_mode: 'local_paper',
    route_managed: true,
    paper_broker: { initial_cash: '100000', commission_bps: '3', minimum_fee: '5', sell_tax_bps: '5', t0_etfs: [] },
    paper_ledger: { generation: 'g1', db: '/tmp/trade_paper.sqlite3' },
  },
  recent_activity: {},
  static_capabilities: { binding_id: 'bind-ui', account_id: '66001234' },
  clients: [],
  client_audit: [],
  agent_check: { steps: [], all_ready: true },
};

let bootstrapCount = 0;
const fetchCalls = [];
async function fakeFetch(url, opts) {
  fetchCalls.push(url);
  if (url === '/api/bootstrap') {
    bootstrapCount += 1;
    if (bootstrapCount === 1) {
      return {
        ok: true, status: 200,
        async json() {
          return {
            schema: 'qmt.manager-ui.v1',
            state_root: '/tmp/state',
            preferences: { theme: 'light' },
            guardian: { running: true, events: [] },
            instances: [JSON.parse(JSON.stringify(baseInst))],
          };
        },
      };
    }
    return {
      ok: false, status: 500,
      async json() { return { error: 'bootstrap backend temporary 500' }; },
    };
  }
  if (url === '/api/instances/biz-ui-1/trade-route') {
    const nextInst = JSON.parse(JSON.stringify(baseInst));
    nextInst.runtime.pid = 43219;
    nextInst.runtime.active_trade_route = 'qmt_counter';
    nextInst.trade_route.mode = 'qmt_counter';
    nextInst.trade_route.active_mode = 'qmt_counter';
    return {
      ok: true, status: 200,
      async json() {
        return {
          effective_route: 'qmt_counter',
          warnings: [],
          instance: nextInst,
        };
      },
    };
  }
  throw new Error('Unexpected fetch: ' + url);
}

const timers = [];
const notices = [];
const sandbox = {
  console,
  fetch: fakeFetch,
  BroadcastChannel: class {
    constructor(name) { this.name = name; }
    postMessage(message) { notices.push([this.name, message]); }
    close() {}
  },
  AbortSignal, clearInterval,
  setTimeout: () => 0,
  setInterval: (fn) => { timers.push(fn); return 1; },
  document: {
    activeElement: null,
    documentElement: { setAttribute() {} },
    getElementById: (id) => getEl(id),
    createElement: (tag) => new FakeElement(tag),
    querySelectorAll: (sel) => {
      if (sel === '#tabs-bar .tab-btn') return tabButtons;
      if (sel === '[data-switch-route]') return [switchBtnCounter];
      return [];
    },
    addEventListener() {},
  },
  window: { matchMedia: () => ({ matches: false }) },
};

(async () => {
  vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(getEl('inst-route-pill').textContent, '路由：Proxy 本地仿真');

  await tabBtnDomain.click();
  await switchBtnCounter.click();
  const confirmBtn = getEl('modal-footer').children.find((b) => b.textContent === '确认切换并重启');
  assert(confirmBtn, 'confirm button must exist');
  await confirmBtn.click();
  await new Promise((r) => setTimeout(r, 20));

  assert.strictEqual(getEl('inst-route-pill').textContent, '路由：直连 QMT 柜台');
  assert(getEl('tab-content').innerHTML.includes('route-card active-qmt'));
  const toasts = getEl('toast-box').children;
  assert(toasts.some((t) => !t.className.includes('error') && t.textContent.includes('已切换至直连 QMT 柜台')));
  assert(toasts.some((t) => t.className.includes('error') && t.textContent.includes('操作已生效，但刷新状态失败：bootstrap backend temporary 500')));
  assert(getEl('workspace').classList.contains('hidden'));
  assert(getEl('btn-shutdown').disabled);
  assert.strictEqual(getEl('guardian-pill').textContent, '实例状态未知');
  const snapshot = (pid) => ({
    ok: true, status: 200,
    async json() {
      return {
        schema: 'qmt.manager-ui.v1', state_root: '/tmp/state',
        preferences: {theme:'light'}, guardian: {running:true, events:[]},
        instances: [{...baseInst, runtime: {...baseInst.runtime, pid}}],
      };
    },
  });
  sandbox.fetch = async () => snapshot(77);
  await timers[0]();
  assert(!getEl('workspace').classList.contains('hidden'));
  assert(getEl('inst-state-pill').textContent.includes('PID 77'));
  const paperCash = getEl('pb-initial-cash');
  const tab = getEl('tab-content');
  tab.contains = input => input === paperCash;
  const renderTab = Object.getOwnPropertyDescriptor(FakeElement.prototype, 'innerHTML');
  Object.defineProperty(tab, 'innerHTML', {
    get() { return renderTab.get.call(this); },
    set(value) { renderTab.set.call(this, value); paperCash.value = '100000'; },
  });
  paperCash.value = '456000';
  for (const input of tab.listeners.input) input({target: paperCash});
  getEl('modal-backdrop').classList.remove('hidden');
  sandbox.fetch = async () => { throw new TypeError('Failed to fetch'); };
  await timers[0]();
  assert(getEl('modal-backdrop').classList.contains('hidden'));
  assert(getEl('workspace').classList.contains('hidden'));
  assert(!getEl('connection-error').classList.contains('hidden'));
  assert(getEl('state-root-label').textContent.includes('上次成功刷新'));

  let resolveOld;
  sandbox.fetch = () => new Promise(resolve => { resolveOld = resolve; });
  const old = timers[0]();
  sandbox.fetch = async () => snapshot(99);
  await getEl('btn-reconnect').click();
  resolveOld(snapshot(1));
  await old;
  assert(getEl('inst-state-pill').textContent.includes('PID 99'));
  assert.strictEqual(paperCash.value, '456000');

  let stops = 0;
  sandbox.fetch = async (url) => {
    if (url.endsWith('/stop')) { stops++; throw new TypeError('Failed to fetch'); }
    return snapshot(101);
  };
  await getEl('btn-proxy-stop').click();
  await new Promise(resolve => setImmediate(resolve));
  assert(getEl('connection-detail').textContent.includes('操作结果未知'));
  assert(getEl('workspace').classList.contains('hidden'));
  await timers[0]();
  assert.strictEqual(stops, 1);
  assert(getEl('inst-state-pill').textContent.includes('PID 101'));

  sandbox.fetch = async (url) => {
    if (url.endsWith('/snippets')) throw new TypeError('Failed to fetch');
    return snapshot(101);
  };
  await tabBtnNetwork.click();
  await new Promise(resolve => setImmediate(resolve));
  assert(getEl('snippet-box').textContent.includes('配置片段生成失败'));
  assert(!getEl('workspace').classList.contains('hidden'));

  sandbox.fetch = async () => ({ok:false, status:403, async json() {return {};}});
  await timers[0]();
  assert(getEl('connection-detail').textContent.includes('授权已失效'));
  assert(getEl('workspace').classList.contains('hidden'));
  sandbox.fetch = async () => snapshot(102);
  await timers[0]();
  await getEl('btn-shutdown').click();
  assert.deepStrictEqual(notices, []);
  const quit = getEl('modal-footer').children.find(b => b.textContent === '确定');
  let quitCalls = 0;
  sandbox.fetch = async (url) => {
    quitCalls++;
    assert.strictEqual(url, '/api/system/shutdown');
    return {ok:true, status:200, async json() {return {stopping:true};}};
  };
  await quit.click();
  await timers[0]();
  assert.strictEqual(quitCalls, 1);
  assert.deepStrictEqual(notices, [['qmt.manager.exit', 'stopped']]);
  assert.strictEqual(getEl('connection-title').textContent, '管理器已退出');
  assert(getEl('btn-reconnect').disabled);
  console.log('UI_SYNC_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
    out = subprocess.check_output([node_bin, '-e', node_driver, str(app_js_path)], text=True)
    assert 'UI_SYNC_OK' in out


def test_guanheng_account_direct_query_keeps_routes_separate(tmp_path, monkeypatch):
    import os
    monkeypatch.syspath_prepend(str(ROOT / 'integrations'))
    monkeypatch.syspath_prepend(str(ROOT))
    from manager.service import ApiError
    from fastapi.testclient import TestClient
    from guanheng_app.app import create_app
    from scripts.project_support.guanheng_start import launch_environment
    from guanheng_app.settings import ConsoleSettings

    for key in list(os.environ):
        if key.startswith('GUANHENG_'):
            monkeypatch.delenv(key)
    class Terminal(DualMockTerminal):
        history_wire = True

        def call(self, op, args, deadline):
            if op == 'GetTradingDays':
                return {'days': [DAY]}
            if op == 'QueryBars':
                from agent.market import encode_bar_response
                rows = {code: [(STAMP, 10, 12, 9, 11, 100, 1100)] for code in args['codes']}
                return dict(shape=args['bar_shape'], protobuf=encode_bar_response(
                    args['codes'], rows, args['period'], args['bar_shape']))
            return super().call(op, args, deadline)

    manager = tmp_path / 'manager'
    pair = tmp_path / 'business'
    qmt = tmp_path / 'custom QMT'
    (qmt / 'python').mkdir(parents=True)
    ctrl = ManagerController(manager, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        draft = dict(role='business', name='自动接入测试', qmt=str(qmt), model='BUSINESS',
                     port=18670, pair=str(pair), binding_id='fixture', environment='live', initial_route='local_paper')
        with pytest.raises(ApiError, match='000000'):
            ctrl.create_instance(dict(draft, account_id='000000'))
        assert not pair.exists()
        ctrl.create_instance(dict(draft, account_id='66001234'))
        assert (pair / 'strategy.py').is_file()
        assert not list((qmt / 'python').iterdir())
        terminal = Terminal(observed_ms=time.time_ns() // 1_000_000)
        svc, _, stop = _start_mtls_proxy(pair, terminal)
        try:
            control = pair / '.manager'

            def mark_ready(mode, generation=None):
                (control / 'process.json').write_text(json.dumps(dict(
                    state='ready', trade_route=mode, generation=generation or str(uuid.uuid4()))))

            mark_ready('local_paper')
            (control / 'network.json').write_text(json.dumps(dict(server='127.0.0.1', port=svc._test_port)))
            config = tmp_path / 'guanheng.local.json'
            material = json.loads((pair / 'client.json').read_bytes())
            for name in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
                material[name] = str((pair / material[name]).resolve())
            material['endpoint'] = f'127.0.0.1:{svc._test_port}'
            connection = tmp_path / 'client.json'
            connection.write_text(json.dumps(material))
            original = json.dumps(dict(qmt_client_stubs=str(pair / 'sdk'),
                                       qmt_market_client_config=str(connection)))
            config.write_text(original)
            with patch('subprocess.Popen') as launch, launch_environment(config, manager) as env:
                with patch.dict(os.environ, env):
                    settings = ConsoleSettings.load(config)
                assert settings.account_source == 'qmt_proxy'
                assert not settings.qmt_account_pair_dir
                assert not settings.qmt_account_snapshot_file
                assert settings.uses_qmt_market
                launch.assert_not_called()

                app = create_app(settings)
                with TestClient(app, base_url='http://localhost') as web:
                    market = app.state.qmt_market
                    account = app.state.qmt_account
                    assert account.market is market
                    with patch('guanheng_app.qmt_market.epoch_time', return_value=STAMP / 1000):
                        assert market.quote('510300.SH', time.monotonic() + 3)['data_available']
                    now = datetime.fromtimestamp(STAMP / 1000 + 600, timezone.utc)
                    with (patch('guanheng_app.qmt_market.utc_now', return_value=now),
                          patch('proxy.services.datetime', wraps=datetime) as proxy_clock):
                        proxy_clock.now.return_value = now
                        for period in ('1m', '5m'):
                            chart = market.chart('510300.SH', period, 10, None, time.monotonic() + 3)
                            assert [bar.close for bar in chart.candles] == [11], chart

                    def read():
                        response = web.get('/v1/ui/account/overview')
                        assert response.status_code == 200, response.text
                        return response.json()

                    def balance(view):
                        return view['groups']['account']['rows'][0]['fields']['available']['value']

                    def source(view):
                        return view['groups']['account']['source']

                    def assert_unavailable(view):
                        assert view['status'] == 'unavailable'
                        assert view['runtime_state'] == 'starting'
                        assert all(not group['rows'] and group['source'] is None for group in view['groups'].values())

                    with patch.object(account, '_batch', wraps=account._batch) as rpc:
                        paper = read()
                        assert paper['status'] == 'complete'
                        assert source(paper)['environment'] == 'simulation'
                        assert balance(paper) == '1000000'
                        cached = read()
                        assert balance(cached) == balance(paper)
                        assert source(cached) == source(paper)
                        assert web.get('/v1/ui/account/context').json()['scope_id'] == source(cached)['scope_id']
                        assert 0 < cached['groups']['account']['valid_for_ms'] <= 10000
                        assert rpc.call_count == 4
                        assert 'GetAccount' not in terminal.calls

                        # 即使缓存未过期，切换中也不能继续展示上一代。
                        next_generation = str(uuid.uuid4())
                        trade_route.begin_switch(pair, 'qmt_counter', pending_generation=next_generation)
                        assert_unavailable(read())
                        assert rpc.call_count == 4
                        trade_route.commit_switch(pair)
                        mark_ready('qmt_counter', next_generation)
                        # 模拟新进程尚未接手端口，旧 Proxy 的回复也不能进入页面。
                        assert_unavailable(read())
                    old_port = svc._test_port
                    stop()
                    svc, _, stop = _start_mtls_proxy(pair, terminal, port=old_port, run_generation=next_generation)
                    # 测试启动器沿用新路由；Web 继续使用同一条可重连连接。
                    counter = read()
                    assert counter['status'] == 'complete', counter
                    assert source(counter)['environment'] == 'live'
                    assert source(counter)['scope_id'] != source(paper)['scope_id']
                    assert balance(counter) == '500000'
                    assert terminal.calls.count('GetAccount') == 1

                    # 第一项查询完成后切路由，必须丢弃整轮。
                    account.batches.clear()
                    original_batch = account._batch
                    def switch_during_round(kind, *args):
                        batch = original_batch(kind, *args)
                        if kind == 'account':
                            trade_route.begin_switch(pair, 'local_paper', pending_generation=str(uuid.uuid4()))
                        return batch
                    with patch.object(account, '_batch', side_effect=switch_during_round):
                        assert_unavailable(read())
                    assert not set(terminal.trade_calls) & {'PlaceLimitOrder', 'CancelOrder'}
                    assert not list(tmp_path.rglob('account-snapshot*.json'))
            assert config.read_text() == original
        finally:
            stop()
    finally:
        ctrl.close()


def test_retire_old_config_requires_free_lock_and_exited_native_process(tmp_path):
    import os
    from manager.runtime import _lease

    store = Instances(tmp_path)
    work = tmp_path / 'data' / 'work'
    job = work / 'quote-factory'
    job.mkdir(parents=True)
    raw = json.dumps({'work': str(work)})
    with closing(sqlite3.connect(store.file)) as db, db:
        db.execute('CREATE TABLE collection_configs(instance_id TEXT PRIMARY KEY, settings_json TEXT NOT NULL)')
        db.execute('INSERT INTO collection_configs VALUES (?, ?)', ('legacy', raw))
    with _lease(work / 'collection.lock') as acquired:
        assert acquired
        with pytest.raises(RuntimeError, match='仍被占用'):
            ManagerController(tmp_path)
    status = job / 'quotefactory.status.json'
    status.write_text(json.dumps({'state': 'running', 'pid': os.getpid()}))
    with pytest.raises(RuntimeError, match='尚未核实'):
        ManagerController(tmp_path)
    status.write_text(json.dumps({'state': 'stopped', 'pid': None}))
    ctrl = ManagerController(tmp_path)
    try:
        assert 'collection_defaults' not in ctrl.bootstrap()
        assert 'storage_root' not in json.dumps(ctrl.export_config())
        with closing(sqlite3.connect(store.file)) as db:
            assert db.execute("SELECT settings_json FROM legacy_collection_configs").fetchone() == (raw,)
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='collection_configs'").fetchone()
    finally:
        ctrl.close()


def test_full_push_remote_csr_issue_never_creates_private_key_on_gateway(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from manager.service import ApiError

    root = tmp_path / 'state'
    ctrl = ManagerController(root, sdk_collector=_mock_sdk_collector, pair_creator=_mock_pair_creator)
    try:
        col = ctrl.create_instance({'role': 'collection', 'qmt': str(tmp_path / 'qmt')})
        assert col['network']['port'] == 18444 and col['model'] == 'WT_QMT_COLLECTION'
        csr = identity.initialize(tmp_path / 'remote')
        before = set(root.rglob('*.key'))
        payload = {'csr': csr.read_text(), 'alias': '观衡全推'}
        with pytest.raises(ApiError, match='布尔值'):
            ctrl.issue_client(col['instance_id'], {**payload, 'writes_enabled': 'false'})
        with pytest.raises(ApiError, match='只读'):
            ctrl.issue_client(col['instance_id'], {**payload, 'writes_enabled': True})
        issued = ctrl.issue_client(col['instance_id'], payload)
        assert not issued['writes_enabled'] and 'PRIVATE KEY' not in json.dumps(issued)
        assert before == set(root.rglob('*.key'))
        assert 'bundle_dir' not in issued and 'client_json' not in issued
        ca = x509.load_pem_x509_certificate(issued['ca'].encode())
        assert issued['ca_sha256'] == ca.fingerprint(hashes.SHA256()).hex()
        cert = x509.load_pem_x509_certificate(issued['certificate'].encode())
        cert.verify_directly_issued_by(ca)
        assert cert.public_key() == x509.load_pem_x509_csr(csr.read_bytes()).public_key()
        assert issued['server'] == 'localhost' and issued['port'] == 18444
        assert not next(c for c in issued['instance']['clients'] if c['client_id'] == issued['client_id'])['bindings']
    finally:
        ctrl.close()


def test_rotate_only_generated_pair_backups(tmp_path):
    from manager.install import _prune_backups, digest
    backups = []
    for i in range(6):
        folder = tmp_path / ('pair-backup-' + str(i)*32)
        previous = folder / 'previous'
        previous.mkdir(parents=True)
        (folder/'next.json').write_text('{}')
        (previous/'strategy.py').write_bytes(b'model')
        (previous/'pair.json').write_text(json.dumps({'files': {'strategy.py': digest(b'model')}}))
        backups.append(folder)
    (backups[0]/'previous'/'mine.txt').touch()
    _prune_backups(backups[-1])
    assert backups[-1].exists() and (backups[0]/'previous'/'mine.txt').exists()
    assert len(list(tmp_path.iterdir())) == 4
