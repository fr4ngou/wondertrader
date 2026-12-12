"""Offline loopback services, persistent drain and one-run preflight acceptance."""

from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sys
from threading import Thread
from time import monotonic, sleep

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng_manager'))

from guanheng_manager.connections import adapter_imports
from guanheng_manager.http import ManagerServer, portable
from guanheng_manager.preflight import Conflict, Preflight
from guanheng_manager.service import Manager
from guanheng_manager.state import SERVICES, Store, private_root, read, write


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def request(server, method, route, value=None, headers=None):
    conn = HTTPConnection('127.0.0.1', server.server_port, timeout=8)
    try:
        conn.request(method, route, body=json.dumps(value).encode() if value is not None else None,
                     headers={'Content-Type': 'application/json', **(headers or {})})
        reply = conn.getresponse()
        return reply.status, reply.getheaders(), reply.read()
    finally:
        conn.close()


@pytest.fixture
def running(tmp_path):
    adapter_imports()
    store = Store(tmp_path)
    private = private_root(tmp_path, mock=True)
    version, config = store.current()
    store.publish(config | {'web_port': port(), 'wt_monitor_port': port(),
                            'autostart_services': ['web', 'wt_monitor']}, version)
    app = Manager(store, private, mock=True)
    with ManagerServer(0, app) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        app.start()
        deadline = monotonic() + 8
        try:
            while monotonic() < deadline and app.guardian.snapshot()['web']['state'] != 'ready':
                sleep(.05)
            assert app.guardian.snapshot()['web']['state'] == 'ready'
            yield app, server
        finally:
            for name in reversed(SERVICES):
                assert app.guardian.stop(name, timeout=3)
            runner.join(timeout=.2)
            if runner.is_alive():
                server.shutdown()
                runner.join()
            app.close()


def test_ticket_origin_controllers_and_resumable_exit(running):
    app, server = running
    assert request(server, 'GET', '/api/status')[0] == 403
    assert request(server, 'GET', '/', headers={'Host': 'example.invalid'})[0] == 403
    page = request(server, 'GET', '/')[2].decode()
    assert page.count('data-page=') == 7
    ticket = server.tickets.mint()
    assert request(server, 'POST', '/api/system/ticket', {'ticket': ticket},
                   {'Origin': 'https://other.invalid'})[0] == 403
    code, headers, _ = request(server, 'POST', '/api/system/ticket', {'ticket': ticket}, {'Origin': server.origin})
    assert code == 200
    cookie = dict((key.lower(), value) for key, value in headers)['set-cookie']
    assert 'HttpOnly' in cookie and 'SameSite=Strict' in cookie
    assert request(server, 'POST', '/api/system/ticket', {'ticket': ticket}, {'Origin': server.origin})[0] == 403
    authed = {'Origin': server.origin, 'Cookie': cookie.split(';', 1)[0]}
    path = '/internal/strategy-preflight'
    assert request(server, 'POST', path, {}, authed)[0] == 403
    assert request(server, 'POST', path, {}, {'Authorization': 'Bearer ' + app.manager_token,
                                               'Sec-Fetch-Site': 'same-origin'})[0] == 403
    assert request(server, 'POST', path, {}, {'Authorization': 'Bearer ' + app.web_token})[0] == 403
    assert request(server, 'POST', path, {}, {'Authorization': 'Bearer ' + app.manager_token})[0] == 400

    flags = app.store.root / 'cache/mock-activity.json'
    write(flags, {'backtest_tasks': [{'run_id': 'work-1'}]})
    route = '/api/system/exit/'
    code, _, raw = request(server, 'POST', route + 'prepare', {'close': False}, authed)
    assert code == 200 and json.loads(raw)['state'] == 'waiting'
    drain = app.intent()['id']
    assert app.web('GET', '/internal/activity')['active_drain_id'] == drain
    assert request(server, 'POST', route + 'continue', {}, authed)[0] == 200
    assert app.guardian.snapshot()['web']['pid'] is not None
    write(flags, {'complete': False})
    assert json.loads(request(server, 'POST', route + 'continue', {}, authed)[2])['state'] == 'waiting'
    flags.unlink()
    assert request(server, 'POST', route + 'cancel', {}, authed)[0] == 200
    assert app.web('GET', '/internal/activity')['active_drain_id'] is None
    assert json.loads(request(server, 'POST', route + 'prepare', {'close': False}, authed)[2])['state'] == 'prepared'
    assert json.loads(request(server, 'POST', route + 'continue', {}, authed)[2])['state'] == 'completed'
    assert not any(row['pid'] for row in app.guardian.snapshot().values())


def test_stop_rechecks_target_after_signal_helper_error(running, monkeypatch):
    app, _ = running
    signal = app.guardian._signal

    def sent_but_failed(pid, birth):
        signal(pid, birth)
        raise OSError('signal helper exited')

    monkeypatch.setattr(app.guardian, '_signal', sent_but_failed)
    assert app.guardian.stop('web', timeout=5)


def test_resume_after_web_exit_still_checks_wt(running, monkeypatch):
    app, _ = running
    assert app.exit('prepare', close=False)['state'] == 'prepared'
    stop = app.guardian.stop

    def late_stop(name):
        assert stop(name)
        return name != 'web'

    monkeypatch.setattr(app.guardian, 'stop', late_stop)
    assert app.exit('continue') == {'state': 'stop_timeout', 'remaining': ['web']}
    monkeypatch.setattr(app.guardian, 'stop', stop)
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': True})
    assert app.exit('continue')['state'] == 'waiting'
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': False})
    assert app.exit('continue')['state'] == 'completed'
    assert app.intent()['web_drained']


def test_config_atomic_publication_and_preflight_single_run(tmp_path):
    store = Store(tmp_path)
    version, config = store.current()
    assert version == 1
    bad = tmp_path / 'bad-wt.json'
    write(bad, {'password': None})
    with pytest.raises(ValueError):
        store.publish(config | {'wt_credentials_file': str(bad)}, version)
    assert store.current() == (version, config)
    assert [item.name for item in store.config.iterdir()] == ['1']

    wt = tmp_path / 'monitor.json'
    write(wt, {'password': 'private', 'loginid': 'ops', 'group_id': 'alpha', 'allow_group_control': True})
    strategies = tmp_path / 'strategies'
    strategy = strategies / 'sample'
    strategy.mkdir(parents=True)
    (strategy / 'run.py').touch()
    write(strategy / 'strategy.json', {'id': 'sample', 'schema_version': 1, 'online': {}})
    client_id = 'a' * 32
    destination = tmp_path / 'connections' / 'strategy' / client_id
    destination.mkdir(parents=True)
    (destination / 'client.json').touch()
    deployment = {'enable_execution': True, 'binding_id': 'account-alpha', 'client': str(destination / 'client.json')}
    write(strategy / 'online.local.json', deployment)
    config |= {'wt_credentials_file': str(wt), 'strategy_root': str(strategies),
               'strategies': {'alpha': {'strategy_id': 'sample', 'strategy_version': 'v1', 'directory': 'sample'}},
               'connections': {'strategy': client_id}}
    version = store.publish(config, version)
    assert 'connections' not in portable(config)['data'] and 'wt_credentials_file' not in portable(config)['data']
    assert read(store.config / str(version) / 'guanheng.local.json')['runs_root'] == str(tmp_path / 'runs')

    epoch = [1]

    def runtime_info(_path, _stubs):
        return {'source_id': 'src-alpha', 'agent_ready': True, 'role': 'business',
                'api_version': 2, 'process_generation': 'proxy', 'capabilities': ['bound_commands'],
                'account': {'binding_id': 'account-alpha', 'active_trade_route': 'local_paper',
                            'route_epoch': epoch[0], 'paper_ledger_generation': 'generation',
                            'route_committed': True, 'writes_enabled': True}}

    initial = {'group_id': 'alpha', 'strategy_id': 'sample', 'strategy_version': 'v1',
               'config_version': version, 'parameters_digest': '0' * 64}
    manager = Preflight(store, runtime_info)
    for field in ('client', 'binding_id'):
        write(strategy / 'online.local.json', {k: v for k, v in deployment.items() if k != field})
        assert manager.submit(initial)['blocking_reasons']
    write(strategy / 'online.local.json', deployment)
    for override in ({'api_version': 3}, {'process_generation': ''}, {'capabilities': []}):
        invalid = Preflight(store, lambda *args: runtime_info(*args) | override)
        assert invalid.submit(initial)['blocking_reasons']
    accepted = manager.submit(initial)
    assert not accepted['blocking_reasons'] and 'account-alpha' not in str(accepted)
    paper = initial | {'preflight_id': accepted['preflight_id'], 'operation_id': 'op', 'run_id': 'run'}
    epoch[0] += 1
    with pytest.raises(Conflict):
        manager.submit(paper)
    new = manager.submit(initial)
    paper['preflight_id'] = new['preflight_id']
    result = manager.submit(paper)
    descriptor = (tmp_path / 'runs' / result['descriptor_ref']).read_bytes()
    assert result['descriptor_digest'] == sha256(descriptor).hexdigest()
    assert json.loads(descriptor)['route_epoch'] == 2
    assert Preflight(store, runtime_info).submit(paper) == result
    with pytest.raises(Conflict):
        manager.submit(paper | {'operation_id': 'duplicate', 'run_id': 'different'})


def test_local_key_and_csr_activation(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import ExtendedKeyUsageOID

    adapter_imports()
    from proxy.identity import PEM, certificate, common_name, private_key

    store = Store(tmp_path)
    app = Manager(store, private_root(tmp_path, mock=True), mock=True)
    request_pem = app.connections.csr('business')
    assert 'PRIVATE KEY' not in request_pem
    csr = x509.load_pem_x509_csr(request_pem.encode())
    ca_key = private_key()
    authority = common_name('mock-ca')
    ca = certificate(authority, ca_key.public_key(), authority, ca_key)
    leaf = certificate(csr.subject, csr.public_key(), authority, ca_key, ExtendedKeyUsageOID.CLIENT_AUTH)
    version, config = store.current()
    args = {'certificate': leaf.public_bytes(PEM).decode(), 'ca': ca.public_bytes(PEM).decode(),
            'server': 'localhost', 'port': 18443}
    with pytest.raises(ValueError, match='SHA-256'):
        app.connections.activate('business', config, version, ca_sha256='0' * 64, **args)
    app.connections.activate('business', config, version, ca_sha256=ca.fingerprint(hashes.SHA256()).hex(), **args)
    version, config = store.current()
    connection = store.connection(config, 'business')
    assert set(item.name for item in connection.parent.iterdir()) == {'client.id', 'client.json', 'client.key', 'client.pem', 'ca.pem'}
    settings = read(store.config / str(version) / 'guanheng.local.json')
    assert settings['qmt_market_client_config'] == str(connection)
    assert settings['account_source'] == 'qmt_proxy'
    assert 'qmt_market_capabilities_file' not in settings
