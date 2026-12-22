"""Offline loopback services, persistent drain and one-run preflight acceptance."""

from hashlib import md5, sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sqlite3
import sys
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng_manager'))

from guanheng_manager.connections import adapter_imports
from guanheng_manager.http import ManagerServer, log_tail, portable
from guanheng_manager.service import Manager
from guanheng_manager.state import Conflict, SERVICES, Store, private_root, read, write


def test_windows_log_tail_reads_mixed_encodings_and_redacts(tmp_path):
    app = SimpleNamespace(store=SimpleNamespace(root=tmp_path), manager_token='secret-one',
                          web_token='secret-two', wake_token='secret-three')
    (tmp_path / 'logs').mkdir()
    (tmp_path / 'logs/web.log').write_bytes(
        b'x' * 33000 + b'\r\n' + '观衡登录成功 secret-one\r\n'.encode('gbk')
        + '复权因子同步完成 secret-two\nsecret-three'.encode('utf-8'))
    result = log_tail(app, 'web')
    assert result.endswith('观衡登录成功 [redacted]\r\n复权因子同步完成 [redacted]\n[redacted]')
    assert 'secret' not in result and result.count('x') < 32768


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
    assert '/admin/manager.js' in page and 'data-page=' not in page
    ticket = server.tickets.mint()
    assert request(server, 'POST', '/api/system/ticket', {'ticket': ticket},
                   {'Origin': 'https://other.invalid'})[0] == 403
    code, headers, body = request(server, 'POST', '/api/system/ticket', {'ticket': ticket}, {'Origin': server.origin})
    assert code == 200
    assert not any(key.lower() == 'set-cookie' for key, _ in headers)
    session = json.loads(body)['session']
    assert request(server, 'POST', '/api/system/ticket', {'ticket': ticket}, {'Origin': server.origin})[0] == 403
    authed = {'Origin': server.origin, 'X-Guanheng-Session': session}
    assert request(server, 'GET', '/api/status', headers={'Cookie': 'ghm_session=' + session})[0] == 403
    assert request(server, 'GET', '/api/status', headers=authed | {'Origin': 'http://127.0.0.1:1'})[0] == 403
    assert request(server, 'GET', '/api/diagnostics', headers=authed)[2].startswith(b'PK')
    # 策略预检内部接口已下线，唤醒接口仍执行严格的独立服务令牌鉴权与浏览器请求头隔离
    assert request(server, 'POST', '/internal/strategy-preflight', {}, {'Authorization': 'Bearer ' + app.manager_token})[0] in (400, 403, 404)
    wake_path = '/api/system/wake'
    assert request(server, 'POST', wake_path, {}, authed)[0] == 403
    assert request(server, 'POST', wake_path, {}, {'Authorization': 'Bearer ' + app.wake_token,
                                                   'Sec-Fetch-Site': 'same-origin'})[0] == 403
    assert request(server, 'POST', wake_path, {}, {'Authorization': 'Bearer ' + app.web_token})[0] == 403
    assert request(server, 'POST', wake_path, {'invalid': 1}, {'Authorization': 'Bearer ' + app.wake_token})[0] == 400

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
    assert app.exit('prepare')['state'] == 'prepared'
    assert app.guardian.snapshot()['wt_monitor']['pid']
    assert app.intent()['state'] == 'prepared' and app.intent()['stop_started'] and not app.closing.is_set()
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': True})
    assert app.exit('continue')['state'] == 'waiting'
    assert app.exit_status()['state'] == 'waiting'
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': False})
    assert app.exit('continue')['state'] == 'completed'
    assert app.intent()['web_drained']


def test_config_atomic_publication_and_retired_preflight_cleanup(tmp_path):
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
    write(destination / 'client.json', {'ca_file': 'ca.pem', 'client_id_file': 'client.id'})
    (destination / 'ca.pem').write_text('mock')
    (destination / 'client.id').write_text('mock-client')
    deployment = {'enable_execution': True, 'binding_id': 'account-alpha', 'client': str(destination / 'client.json')}
    write(strategy / 'online.local.json', deployment)
    config |= {'wt_credentials_file': str(wt), 'strategy_root': str(strategies),
               'strategies': {'alpha': {'strategy_id': 'sample', 'strategy_version': 'v1', 'directory': 'sample'}},
               'connections': {'strategy': client_id}}
    version = store.publish(config, version)
    assert 'connections' not in portable(config)['data'] and 'wt_credentials_file' not in portable(config)['data']
    assert read(store.config / str(version) / 'guanheng.local.json')['runs_root'] == str(tmp_path / 'runs')
    Manager(store, private_root(tmp_path, mock=True), mock=True)
    with store.connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'confirmed_runs' not in tables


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


def test_cancel_after_partial_stop_restarts_web_and_only_releases_matching_drain(running, monkeypatch):
    app, _ = running
    assert app.exit('prepare')['state'] == 'prepared'
    stop = app.guardian.stop
    monkeypatch.setattr(app.guardian, 'stop', lambda name: False if name == 'wt_monitor' else stop(name))
    assert app.exit('continue')['state'] == 'stop_timeout'
    assert app.intent()['remaining'] == ['wt_monitor']
    assert app.guardian.snapshot()['web']['pid'] is None
    assert app.exit('prepare')['state'] == 'prepared'
    assert app.exit('cancel')['state'] == 'resuming'
    assert app.guardian.snapshot()['web']['desired']
    deadline = monotonic() + 8
    while monotonic() < deadline and app.guardian.snapshot()['web']['state'] != 'ready':
        sleep(.05)
    with app.mutation:
        app.reconcile_exit()
    assert app.intent()['state'] == 'resumed' and not app.closing.is_set()
    assert app.web('GET', '/internal/activity')['active_drain_id'] is None


def test_tray_exit_empty_wt_rechecks_registration_and_upgrades_stop_only(running, monkeypatch):
    app, server = running
    monkeypatch.setattr(app, 'read_wt', lambda *_: None)
    path = app.store.root / 'wt-monitor' / 'data.db'
    assert app.exit('prepare', close=False)['state'] == 'waiting'
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE groups(groupid TEXT)')
        assert app.exit('prepare')['activity']['wt_unknown']
        db.execute('CREATE TABLE schedules(appid TEXT)')
        db.commit()
        assert app.exit('prepare')['state'] == 'prepared'
        db.execute("INSERT INTO schedules VALUES ('late')")
        db.commit()
        with pytest.raises(Conflict, match='无法核实策略状态'):
            app.tray_exit()
        assert not app.closing.is_set()
        assert app.guardian.snapshot()['web']['pid']
        db.execute('DELETE FROM schedules')
        db.execute("INSERT INTO groups VALUES ('live')")
        db.commit()
        assert app.exit('prepare')['state'] == 'waiting'
        db.execute('DELETE FROM groups')
    db.close()
    assert app.exit('prepare', close=False)['state'] == 'prepared'
    app.tray_exit()
    assert app.closing.is_set() and app.intent()['state'] == 'completed'
    assert app.intent()['close']
    assert not any(s['pid'] or s['desired'] for s in app.guardian.snapshot().values())
    session = server.tickets.exchange(server.tickets.mint())
    code, _, body = request(server, 'GET', '/api/system/exit-notice', headers={'X-Guanheng-Session': session})
    assert code == 200 and json.loads(body) == {'closing': True}


def test_tray_exit_preserves_busy_services_and_does_not_leave_new_pause(running, monkeypatch):
    app, _ = running
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': True})
    with pytest.raises(Conflict, match='在线策略'):
        app.tray_exit()
    assert app.web('GET', '/internal/activity')['active_drain_id'] is None
    assert not app.closing.is_set()
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': False})
    write(app.store.root / 'cache/mock-activity.json', {'backtest_tasks': [{'run_id': 'busy'}]})
    with pytest.raises(Conflict, match='回测'):
        app.tray_exit()
    assert app.guardian.snapshot()['web']['pid'] and app.guardian.snapshot()['wt_monitor']['pid']
    assert app.intent()['state'] == 'resumed'


def test_tray_exit_rechecks_watchdog_after_web_stops(running, monkeypatch):
    app, _ = running
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': not app.guardian.snapshot()['web']['pid']})
    with pytest.raises(Conflict, match='在线策略'):
        app.tray_exit()
    assert not app.closing.is_set()
    assert app.guardian.snapshot()['wt_monitor']['pid']
    assert app.intent()['remaining'] == ['wt_monitor']
    assert app.exit_status()['state'] == 'waiting'
    monkeypatch.setattr(app, 'read_wt', lambda *_: {'running': False})
    app.tray_exit()
    assert app.closing.is_set()


def test_unreachable_wt_blocks_exit_but_allows_explicit_resume(running, monkeypatch):
    app, _ = running

    def offline(*_):
        raise ConnectionRefusedError()

    monkeypatch.setattr(app, 'read_wt', offline)
    write(app.store.root / 'cache/mock-activity.json', {'complete': False})
    check = app.exit('prepare')
    assert check['state'] == 'waiting' and check['activity']['wt_unknown']
    assert app.exit('continue')['state'] == 'waiting'
    assert app.exit('cancel')['state'] == 'resumed'
    assert app.web('GET', '/internal/activity')['active_drain_id'] is None


def test_reconcile_pending_exit_never_releases_foreign_drain(running):
    app, _ = running
    with app.mutation:
        assert app.exit('prepare')['state'] == 'prepared'
        previous = app.intent()
        write(app.intent_file, previous | {'web_drained': False})
        app.reconcile_exit()
        assert app.intent()['web_drained']
        write(app.intent_file, previous | {'id': '9' * 32})
        app.reconcile_exit()
        assert app.exit_status()['warning']
        with pytest.raises(Conflict):
            app.exit('cancel')
        assert app.web('GET', '/internal/activity')['active_drain_id'] == previous['id']
        write(app.intent_file, previous)
        assert app.exit('cancel')['state'] == 'resumed'


def test_guardian_keeps_stop_timeout_and_unverifiable_process(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from guanheng_manager import guardian
    private = private_root(tmp_path, True)
    watch = guardian.Guardian(tmp_path, private, Mock(), Mock(), [])
    watch.units['web'] = guardian.Unit(pid=101, birth='a', state='ready')
    monkeypatch.setattr(watch, '_signal', Mock())
    monkeypatch.setattr(guardian, 'process_identity', lambda pid, **_: 'a')
    assert not watch.stop('web', timeout=0)
    watch.tick('web')
    assert watch.snapshot()['web']['state'] == 'stop_timeout'
    monkeypatch.setattr(guardian, 'process_identity', Mock(side_effect=PermissionError))
    watch.tick('web')
    assert not watch.stop('web') and watch.snapshot()['web']['state'] == 'unknown'
    assert watch.snapshot()['web']['pid'] == 101
    watch._signal.assert_called_once()
    watch.spec.assert_not_called()
    watch.probe.assert_not_called()
    monkeypatch.setattr(guardian, 'process_identity', lambda pid, **_: 'b')
    watch.tick('web')
    assert watch.snapshot()['web']['state'] == 'stopped'


def test_guardian_resumes_past_five_failures_and_retries_at_most_every_five_minutes(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from guanheng_manager import guardian

    private = private_root(tmp_path, True)
    write(private / 'services.json', {'collection': {'wanted': True, 'failures': 5}}, private=True)
    spec = Mock(side_effect=sqlite3.OperationalError('service unavailable'))
    watch = guardian.Guardian(tmp_path, private, spec, Mock(), [])
    watch.tuning['guardian_max_seconds'] = 1800  # Older tuning files may request a longer cap.
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr(guardian, 'monotonic', clock)
    monkeypatch.setattr(guardian, 'time', clock)

    for attempt, delay in enumerate((64, 128, 256, 300, 300), start=1):
        watch.tick('collection')
        state = watch.snapshot()['collection']
        assert state['state'] == 'backoff' and state['failures'] == attempt + 5
        assert state['retry_in_seconds'] == delay
        watch = guardian.Guardian(tmp_path, private, spec, Mock(), [])
        clock.return_value += delay - 1
        watch.tick('collection')
        assert spec.call_count == attempt
        clock.return_value += 1

    assert watch.stop('collection')
    watch.tick('collection')
    assert spec.call_count == 5


def test_windows_process_identity_checks_liveness_after_low_access_identity_probe(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    from guanheng_app import process_evidence
    from guanheng_manager import collection, guardian

    winapi = SimpleNamespace(OpenProcess=Mock(), GetExitCodeProcess=Mock(), CloseHandle=Mock(),
                             WaitForSingleObject=Mock(), WAIT_OBJECT_0=0, WAIT_TIMEOUT=258)
    windows = SimpleNamespace(name='nt')
    monkeypatch.setattr(guardian, 'os', windows)
    monkeypatch.setattr(process_evidence, 'os', windows)
    monkeypatch.setattr(process_evidence, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(process_evidence, '_winapi', winapi, raising=False)
    monkeypatch.setattr(process_evidence, 'ctypes', ctypes, raising=False)
    monkeypatch.setattr(process_evidence, 'w', wintypes, raising=False)

    def get_times(handle, creation, *_):
        assert handle == 42
        creation_time = ctypes.cast(creation, ctypes.POINTER(wintypes.FILETIME)).contents
        creation_time.dwHighDateTime = 1
        creation_time.dwLowDateTime = 123
        return True

    monkeypatch.setattr(process_evidence, '_get_times', get_times, raising=False)
    for probe, evidence in ((process_evidence.identity, {'pid': 101, 'created': str((1 << 32) + 123)}),
                            (guardian.process_identity, str((1 << 32) + 123))):
        winapi.OpenProcess.reset_mock()
        winapi.CloseHandle.reset_mock()
        winapi.OpenProcess.side_effect = [42, 43]
        winapi.GetExitCodeProcess.return_value = 259
        winapi.WaitForSingleObject.return_value = winapi.WAIT_TIMEOUT
        assert probe(101) == evidence
        assert winapi.OpenProcess.call_args_list == [call(0x1000, False, 101), call(0x00100000, False, 101)]
        winapi.WaitForSingleObject.assert_called_with(43, 0)
        assert winapi.CloseHandle.call_args_list == [call(43), call(42)]

        winapi.OpenProcess.side_effect = [42, 43]
        winapi.WaitForSingleObject.return_value = winapi.WAIT_OBJECT_0
        assert probe(101) is None  # 259 is also a valid exit code of a terminated process.

        winapi.CloseHandle.reset_mock()
        winapi.OpenProcess.side_effect = [42]
        winapi.GetExitCodeProcess.return_value = 1
        assert probe(101) is None
        winapi.CloseHandle.assert_called_once_with(42)

        missing = OSError()
        missing.winerror = 87
        denied = PermissionError()
        denied.winerror = 5
        winapi.OpenProcess.side_effect = [missing, denied]
        assert probe(101) is None
        with pytest.raises(PermissionError):
            probe(101)

        winapi.GetExitCodeProcess.return_value = 259
        winapi.OpenProcess.reset_mock()
        winapi.OpenProcess.side_effect = [42]
        assert probe(101, expected_created='reused-pid') is None
        winapi.OpenProcess.assert_called_once_with(0x1000, False, 101)

        winapi.OpenProcess.side_effect = [42, denied]
        with pytest.raises(PermissionError):
            probe(101)

    winapi.OpenProcess.side_effect = [42]
    unit = guardian.Unit(pid=101, birth='reused-pid')
    assert guardian.Guardian._live(None, unit) is False

    config = {'storage_root': str(tmp_path), 'runtime_dir': str(tmp_path), 'receipts_dir': ''}
    write(tmp_path / 'quotefactory.status.json', {'pid': 101, 'created_at': 'reused-pid', 'state': 'running'})
    winapi.OpenProcess.reset_mock()
    winapi.OpenProcess.side_effect = [42]
    assert collection.collection_status(config)[0] == 'unknown'
    winapi.OpenProcess.assert_called_once_with(0x1000, False, 101)


def test_deployed_backtests_use_shared_market_paths_and_configurable_archive(tmp_path):
    store = Store(tmp_path / 'deploy')
    version, config = store.current()
    generated = read(store.config / str(version) / 'guanheng.local.json')
    assert Path(generated['backtest_archive_root']) == Path(__file__).resolve().parents[3] / 'build/backtests'
    archive = tmp_path / 'local-backtests'
    version = store.publish(config | {'backtest_archive_root': str(archive)}, version)
    folder = store.config / str(version)
    generated = read(folder / 'guanheng.local.json')
    assert generated['backtest_archive_root'] == str(archive)
    assert generated['market_data_config'] == str(folder / 'market_data.json')
    assert read(folder / 'market_data.json') == {
        'collection_enabled': config['collection_enabled'],
        'storage_root': config['storage_root'], 'calendar_file': config['calendar_file'],
        'session_file': str(Path(__file__).resolve().parents[3] / 'dist/common/sessions.json'), 'version': version}


def test_windows_default_market_data_is_outside_the_build_tree(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from guanheng_manager import state

    monkeypatch.setattr(state, 'os', SimpleNamespace(name='nt'))
    assert state.defaults(tmp_path / 'guanheng-manager')['storage_root'] == r'D:\market-data'


def test_upgrade_republishes_reader_lifecycle(tmp_path):
    from guanheng_manager.configuration import initialize_settings

    store = Store(tmp_path / 'deploy')
    version = initialize_settings(store)
    path = store.config / str(version) / 'market_data.json'
    previous = read(path)
    was_enabled = previous.pop('collection_enabled')
    write(path, previous)
    next_version = initialize_settings(store)
    assert next_version == version + 1 and initialize_settings(store) == next_version
    assert read(store.config / str(next_version) / path.name)['collection_enabled'] is was_enabled


def test_collection_upgrade_keeps_the_existing_data_directory(tmp_path):
    from guanheng_manager.collection import locations
    from guanheng_manager.configuration import initialize_settings
    from guanheng_manager.state import ROOT

    store = Store(tmp_path / 'deploy')
    version, config = store.current()
    data = tmp_path / 'existing-data'
    version = store.publish(config | {'storage_root': str(data)}, version)
    old = store.config / str(version) / 'collection.json'
    legacy = read(old)
    legacy.pop('runtime_dir')
    write(old, legacy)
    assert locations(legacy)[1] == data / 'work/quote-factory'

    upgraded = initialize_settings(store)
    assert upgraded == version + 1 and initialize_settings(store) == upgraded
    assert read(old) == legacy
    assert read(store.settings_path)['storage_root'] == str(data)
    assert locations(read(store.config / str(upgraded) / 'collection.json')) == (
        data / 'work', ROOT / 'build/quote-factory', data / 'history')


def test_tray_uses_pointer_sized_handles(monkeypatch):
    import ctypes
    from ctypes import wintypes
    from unittest.mock import Mock
    adapter_imports()
    from manager.tray import SystemTray

    dlls = Mock()
    user = dlls.user32
    dlls.kernel32.GetModuleHandleW.return_value = 0x100000001
    user.CreateWindowExW.return_value = 0x100000002
    user.LoadImageW.return_value = 0x100000003
    user.LoadIconW.return_value = 0x100000004
    user.GetMessageW.return_value = 0
    monkeypatch.setattr(ctypes, 'windll', dlls, raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    SystemTray()._run_win32()
    assert dlls.kernel32.GetModuleHandleW.restype is wintypes.HMODULE
    assert user.CreateWindowExW.restype is wintypes.HWND
    assert user.CreateWindowExW.call_args.args[-2] == 0x100000001
    assert user.CreatePopupMenu.restype is wintypes.HMENU
    assert user.DefWindowProcW.restype is wintypes.LPARAM
    assert user.PostMessageW.argtypes[0] is wintypes.HWND


def test_window_wake_reuses_handle_until_closed(running, monkeypatch):
    from unittest.mock import Mock
    from guanheng_manager.guardian import loopback_http
    from manager import tray

    app, server = running
    mint = Mock(wraps=server.open_url)
    launch = Mock(return_value=True)
    monkeypatch.setattr(tray, 'open_app_window', launch)
    window = server.window = tray.ManagerWindow('观衡服务管理器', mint)
    app.wake = window.open
    windows = window._windows = Mock()
    windows.find.return_value = None
    assert window.title.encode() in request(server, 'GET', '/')[2]
    assert window.title != tray.ManagerWindow('观衡服务管理器', mint).title
    assert window.open()
    watcher = window._opening
    assert window.open()  # Edge 还没打开，合并请求
    windows.find.return_value = 0x100000001
    watcher.join(timeout=2)
    assert window._opening is None
    loopback_http(server.server_port, 'POST', '/api/system/wake', app.wake_token, {})
    windows.activate.assert_called_once_with(0x100000001)
    assert launch.call_count == mint.call_count == 1

    windows.find.return_value = None
    assert window.open()  # 关窗后立即重开
    watcher = window._opening
    windows.find.return_value = 0x100000002
    watcher.join(timeout=2)
    assert launch.call_count == mint.call_count == 2
    assert launch.call_args_list[0] != launch.call_args_list[1]


def test_edge_window_matching_and_restore(monkeypatch):
    import ctypes
    from unittest.mock import Mock
    adapter_imports()
    from manager import tray

    user = Mock()
    monkeypatch.setattr(ctypes, 'WinDLL', Mock(return_value=user), raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    windows = tray._Windows()
    hwnd = 0x100000001
    title = '观衡服务管理器 · 12345678'
    names = {1: title, 2: title, 3: title + '9', hwnd: title + ' - Microsoft Edge'}

    def copy(buffer, value):
        buffer.value = value
        return len(value)

    user.IsWindowVisible.side_effect = lambda h: h != 1
    user.GetWindowTextW.side_effect = lambda h, buf, n: copy(buf, names[h])
    user.GetClassNameW.side_effect = lambda h, buf, n: copy(buf, 'Tray' if h == 2 else 'Chrome_WidgetWin_1')
    user.EnumWindows.side_effect = lambda visit, data: all(visit(h, data) for h in names)
    assert windows.find('QMT Proxy 多实例管理器') is None
    assert windows.find(title) == hwnd
    user.IsIconic.side_effect = [False, True]
    windows.activate(hwnd)
    user.ShowWindowAsync.assert_not_called()
    windows.activate(hwnd)
    user.ShowWindowAsync.assert_called_once_with(hwnd, 9)
    assert user.SetForegroundWindow.call_count == 2


def wt_password(value):
    return md5(value.encode(), usedforsecurity=False).hexdigest()


def test_initialize_preserves_connections_and_explicit_overrides(tmp_path):
    from guanheng_manager.initialize import provision

    class Native:
        def __init__(self, path):
            self.db = sqlite3.connect(path)
            self.db.executescript('CREATE TABLE users(loginid TEXT); CREATE TABLE schedules(appid TEXT); '
                                  'CREATE TABLE groups(groupid TEXT);')

        def get_db(self):
            return self.db

        def get_user(self, user):
            return None

        def add_user(self, info, admin):
            assert info['role'] == 'observer' and info['products'].split(',') == ['guanheng', *(f'guanheng_{i:02}' for i in range(1, 9))]
            assert info['passwd'] == wt_password(read(tmp_path / 'defaults/wt-login.json')['password'])
            self.db.execute('INSERT INTO users VALUES (?)', (info['loginid'],))
            self.db.commit()

    store = Store(tmp_path)
    version, config = store.current()
    client = tmp_path / 'connections/fullpush' / ('b' * 32)
    client.mkdir(parents=True)
    write(client / 'client.json', {'test': True})
    store.publish(config | {'connections': {'fullpush': client.name}}, version)
    helper = tmp_path / 'WtDtHelper.dll'
    version = provision(store, helper, Native)
    _, config = store.current()
    assert store.connection(config, 'fullpush') == client / 'client.json'
    assert config['collection_enabled']
    collection = read(Path(config['collection_config']))
    assert collection['data_helper'] == str(helper)
    assert 'writer_close_time' not in collection and collection['archive_time'] == '22:00'
    assert read(Path(config['observation_config']))['data_root'] == str(tmp_path / 'observations')
    credentials = read(Path(config['wt_credentials_file']))
    assert credentials['password_format'] == 'console' and len(credentials['password']) >= 32
    monitor = read(store.config / str(version) / 'native_wt_monitor_config.json')
    assert monitor['allow_group_control'] is True and config['allow_group_control'] is True
    assert monitor['password'] == wt_password(credentials['password'])
    assert provision(store, helper, Native) == version
    custom = tmp_path / 'custom.json'
    write(custom, {'custom': True})
    version = store.publish(config | {'collection_enabled': False, 'collection_config': str(custom)}, version)
    assert provision(store, helper, Native) == version
    assert not store.current()[1]['collection_enabled']
    assert read(custom) == {'custom': True}
    assert read(Path(config['wt_credentials_file'])) == credentials


def test_native_runtime_upgrade_keeps_the_old_published_writer(tmp_path):
    from guanheng_manager.initialize import ROOT, provision

    store = Store(tmp_path)
    version, config = store.current()
    helper = tmp_path / 'helper'
    old = dict(binaries=str(ROOT / 'build/qmt-adapters/runtime'), data_helper=str(helper), archive_time='21:45')
    write(tmp_path / 'custom.json', dict(loginid='mock', password='mock', group_id='mock'))
    config.update(wt_credentials_file=str(tmp_path / 'custom.json'))
    store.publish(config, version, derived={'collection_config': old})
    previous = Path(store.current()[1]['collection_config'])
    version = provision(store, helper, None)
    upgraded = Path(store.current()[1]['collection_config'])
    assert previous != upgraded and read(previous) == old
    assert read(upgraded) == dict(old, binaries=str(ROOT / 'build/wt-native/runtime'))
    assert provision(store, helper, None) == version


def test_unified_history_disables_legacy_tick_archive(tmp_path):
    from guanheng_manager.configuration import apply, document, initialize_settings

    adapter_imports()
    store = Store(tmp_path)
    version, config = store.current()
    legacy = tmp_path / 'writer.json'
    write(legacy, dict(binaries=str(tmp_path), data_helper=str(tmp_path / 'helper'),
                       archive_time='21:45', archive_tick=True))
    store.publish(config | {'collection_config': str(legacy)}, version)
    settings = document(store.current()[1])
    settings['collection']['archive_tick'] = True
    write(store.settings_path, settings)
    version = initialize_settings(store)
    current = read(Path(store.current()[1]['collection_config']))
    assert current['archive_tick'] is False and current['archive_time'] == '21:45'
    assert read(store.settings_path)['collection']['archive_tick'] is False
    assert read(legacy)['archive_tick'] is True
    assert initialize_settings(store) == version
    with pytest.raises(ValueError, match='暂不支持 Tick 转存'):
        apply(store, {'collection': {'archive_tick': True}}, version)


def test_collection_schedule_upgrade_preserves_existing_archive_time(tmp_path):
    from guanheng_manager.configuration import apply, document, initialize_settings

    adapter_imports()
    store = Store(tmp_path)
    version, config = store.current()
    legacy = tmp_path / 'writer.json'
    write(legacy, dict(binaries=str(tmp_path), data_helper=str(tmp_path / 'helper'),
                       archive_time='21:45', writer_close_time='16:20'))
    store.publish(config | {'collection_config': str(legacy)}, version)
    settings = document(store.current()[1])
    settings['collection']['writer_close_time'] = '16:20'
    write(store.settings_path, settings)
    version = initialize_settings(store)
    assert 'writer_close_time' not in read(store.settings_path)['collection']
    assert read(store.settings_path)['collection']['archive_time'] == '21:45'
    upgraded = Path(store.current()[1]['collection_config'])
    assert upgraded != legacy and 'writer_close_time' not in read(upgraded)
    assert read(legacy)['writer_close_time'] == '16:20'
    assert initialize_settings(store) == version

    apply(store, {'collection': {'archive_time': '21:55'}}, version)
    writer = read(Path(store.current()[1]['collection_config']))
    assert 'writer_close_time' not in writer and writer['archive_time'] == '21:55'


@pytest.mark.parametrize('enabled', [False, True])
def test_upgrade_wt_console_login_and_group_control(tmp_path, enabled, monkeypatch):
    from guanheng_manager.configuration import initialize_settings, apply, document
    from guanheng_manager.initialize import provision

    adapter_imports()
    store = Store(tmp_path)
    version, config = store.current()
    path = tmp_path / 'defaults/wt-login.json'
    path.parent.mkdir(mode=0o700)
    login, password = 'gh_1234567890abcdef', '临时账号测试'
    write(path, dict(loginid=login, password=password, group_id='guanheng', allow_group_control=enabled))
    config.update(wt_credentials_file=str(path), allow_group_control=enabled)
    version = store.publish(config, version)
    config.pop('allow_group_control')
    with store.connect() as db:
        db.execute('UPDATE versions SET body=? WHERE version=?', (json.dumps(config), version))
    write(store.settings_path, document(config))
    database = tmp_path / 'wt-monitor/data.db'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE users(loginid TEXT,passwd TEXT,createby TEXT,modifyby TEXT,modifytime TEXT)')
        db.execute('INSERT INTO users VALUES (?,?,?,NULL,NULL)', (login, wt_password(login+password), 'guanheng'))
        db.execute("INSERT INTO users VALUES ('other','unchanged','other',NULL,NULL)")

    def init():
        provision(store, tmp_path / 'helper', None)
        return initialize_settings(store)

    registry = tmp_path / 'services.json'
    write(registry, {'wt_monitor': {'pid': 123, 'created_at': 'mock-start'}})
    monkeypatch.setattr('guanheng_manager.initialize.process_identity', lambda pid, **_: 'mock-start')
    with pytest.raises(RuntimeError, match='停止 WtMonSvr'):
        provision(store, tmp_path / 'helper', None, registry=registry)
    assert 'password_format' not in read(path)
    version = init()
    assert init() == version
    assert read(path) == dict(loginid=login, password=password, group_id='guanheng', password_format='console')
    published = read(store.config / str(version) / 'native_wt_monitor_config.json')
    assert published['password'] == wt_password(password)
    with sqlite3.connect(database) as db:
        assert dict(db.execute('SELECT loginid,passwd FROM users')) == {
            login: wt_password(login + published['password']), 'other': 'unchanged'}
    assert published['allow_group_control'] is enabled
    assert read(store.settings_path)['allow_group_control'] is enabled
    assert 'password' not in store.settings_path.read_text()
    with pytest.raises(ValueError, match='allow_group_control'):
        apply(store, {'allow_group_control': 'false'}, version)
    version = apply(store, {'allow_group_control': not enabled}, version)
    assert init() == version
    assert read(store.config / str(version) / 'native_wt_monitor_config.json')['allow_group_control'] is not enabled


def test_upgrade_does_not_reset_modified_wt_password(tmp_path):
    from guanheng_manager.initialize import provision
    store = Store(tmp_path)
    version, config = store.current()
    path = tmp_path / 'defaults/wt-login.json'
    path.parent.mkdir(mode=0o700)
    login = 'gh_1234567890abcdef'
    write(path, dict(loginid=login, password='outdated', group_id='guanheng'))
    store.publish(config | {'wt_credentials_file': str(path)}, version)
    with sqlite3.connect(tmp_path / 'wt-monitor/data.db') as db:
        db.execute('CREATE TABLE users(loginid TEXT,passwd TEXT,createby TEXT)')
        db.execute("INSERT INTO users VALUES (?,'changed','guanheng')", (login,))
        db.commit()
        with pytest.raises(ValueError, match='未修改密码'):
            provision(store, tmp_path / 'helper', None)
        assert db.execute('SELECT passwd FROM users').fetchone() == ('changed',)
    assert 'password_format' not in read(path)


def test_overview_independent_services_and_all(running):
    app, server = running
    session = server.tickets.exchange(server.tickets.mint())
    auth = {'X-Guanheng-Session': session, 'Origin': server.origin}

    def post(name, action='start'):
        code, _, raw = request(server, 'POST', '/api/services/' + name + '/' + action, {}, auth)
        assert code == 200, raw
        return json.loads(raw)

    assert app.service_status()['collection']['state'] == 'disabled'
    assert 'collection' in post('all')['skipped']
    assert not app.guardian.snapshot()['collection']['desired']
    assert post('observation', 'stop')['stopped']
    version, config = app.store.current()
    app.store.publish(config | {'collection_enabled': True}, version)
    assert not post('all')['skipped']
    deadline = monotonic() + 6
    while monotonic() < deadline and not all(u['pid'] for u in app.service_status().values()):
        sleep(.05)
    for name in ('collection', 'observation', 'wt_monitor', 'web'):
        before = app.guardian.snapshot()
        assert before[name]['pid']
        assert post(name, 'stop')['stopped']
        after = app.guardian.snapshot()
        assert after[name]['pid'] is None
        assert all(after[n]['pid'] == before[n]['pid'] for n in before if n != name)
        post(name)
        deadline = monotonic() + 8
        while monotonic() < deadline and (not app.guardian.snapshot()[name]['pid'] or app.pause_file.exists()):
            sleep(.05)
        assert app.guardian.snapshot()[name]['pid'] and not app.pause_file.exists()
    assert app.web('GET', '/internal/activity')['active_drain_id'] is None


def test_individual_stop_checks_and_releases_admission(running, monkeypatch):
    app, _ = running
    activity = app.store.root / 'cache/mock-activity.json'
    for name in ('web', 'wt_monitor'):
        write(activity, {'backtest_tasks': [{'run_id': 'busy'}]})
        with pytest.raises(Conflict, match='回测'):
            app.stop_service(name)
        write(activity, {})
        with monkeypatch.context() as patch:
            patch.setattr(app, 'read_wt', lambda *_: {'running': True})
            with pytest.raises(Conflict, match='在线策略'):
                app.stop_service(name)
        assert app.web('GET', '/internal/activity')['active_drain_id'] is None
        assert app.guardian.snapshot()[name]['pid']
    monkeypatch.setattr(app, 'archive_busy', lambda: True)
    with pytest.raises(Conflict, match='归档'):
        app.stop_service('collection')


def test_status_without_credentials_and_local_heartbeat(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    adapter_imports()
    store = Store(tmp_path)
    version, config = store.current()
    version = store.publish(config | {'web_python': sys.executable, 'wt_python': sys.executable}, version)
    app = Manager(store, private_root(tmp_path, True))
    state = app.service_status()
    assert state['web']['state'] == 'stopped'
    assert state['collection']['state'] == 'disabled'
    assert state['wt_monitor']['state'] == state['observation']['state'] == 'unconfigured'
    assert set(app.start_services('all')['skipped']) == {'wt_monitor', 'observation', 'collection'}
    assert not app.guardian.snapshot()['wt_monitor']['desired']
    with sqlite3.connect(tmp_path / 'observations/state.sqlite3') as db:
        db.execute('CREATE TABLE kv_state(key, value)')
        db.execute('INSERT INTO kv_state VALUES (?,?)', ('daemon_heartbeat', json.dumps(dict(
            pid=666, state='running', updated_at=datetime.now(timezone.utc).isoformat()))))
    assert app.probe('observation', version, 666) == ('ready', '')
    assert app.probe('observation', version, 667)[0] == 'unknown'
    births = {667: 'parent', 666: 'child'}
    monkeypatch.setattr('guanheng_manager.guardian.process_identity', lambda pid, **_: births.get(pid))
    write(tmp_path / 'cache/observation-worker.json', dict(
        launcher=667, worker=666, launcher_birth='parent', worker_birth='child'))
    assert app.probe('observation', version, 667) == ('ready', '')
    for pid in (666, 667):
        original, births[pid] = births[pid], 'reused'
        assert app.probe('observation', version, 667)[0] == 'unknown'
        births[pid] = original


def test_observation_shutdown_blocks_late_writes(tmp_path):
    from threading import Event
    from unittest.mock import Mock
    from guanheng_app.observation.simple_config import ObservationConfig
    from guanheng_app.observation.task_runner import TaskRunner, TaskSpec

    entered, release = Event(), Event()
    store = Mock()

    def slow():
        entered.set()
        release.wait(5)
        return {'dataset': []}

    runner = TaskRunner(store, ObservationConfig(tmp_path, max_workers=1), [
        TaskSpec('slow', '', ('dataset',), 30, 20, slow),
        TaskSpec('pending', '', (), 30, 20, Mock(return_value={}))])
    try:
        runner.trigger_repair()
        assert entered.wait(2)
        assert not runner.close(cancel_pending=True, grace=.01)
    finally:
        release.set()
        runner.close()
    runner.tasks['pending'].run_fn.assert_not_called()
    store.write_datasets.assert_not_called()
    store.record_run.assert_not_called()


def test_stopped_local_monitor_requires_empty_native_registry(tmp_path, monkeypatch):
    store = Store(tmp_path)
    version, config = store.current()
    login = tmp_path / 'defaults/wt-login.json'
    login.parent.mkdir()
    write(login, {'group_id': 'guanheng', 'loginid': 'sample', 'password': 'mock'})
    version = store.publish(config | {'wt_credentials_file': str(login)}, version)
    app = Manager(store, private_root(tmp_path, True))
    app.guardian.units['web'].pid = 123
    app.guardian.units['web'].version = version
    monkeypatch.setattr(app, 'read_wt', lambda *_: (_ for _ in ()).throw(ConnectionRefusedError()))
    info = dict(complete=False, local_complete=True, active_strategies=[{'state': 'unknown'}],
                active_drain_id='single', pending_operations=[], backtest_tasks=[])
    monkeypatch.setattr(app, 'web', lambda *_: dict(info))
    intent = dict(state='single', id='single', web_drained=False)
    assert app.activity(intent)['wt_unknown']
    with sqlite3.connect(tmp_path / 'wt-monitor/data.db') as db:
        db.execute('CREATE TABLE groups(groupid TEXT)')
        db.execute('CREATE TABLE schedules(appid TEXT)')
        assert app.activity(intent)['complete']
        info.update(local_complete=False)
        assert not app.activity(intent)['complete']
        db.execute("INSERT INTO schedules VALUES ('external')")
        db.commit()
        assert app.activity(intent)['wt_unknown']
