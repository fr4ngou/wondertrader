"""在隔离目录运行真正的 Guanheng Server，行情、策略、观察进程仅用 mock。"""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sys
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng_manager'))
from guanheng_manager.configuration import initialize_settings
from guanheng_manager.connections import adapter_imports
from guanheng_manager.guardian import Guardian
from guanheng_manager.launcher import Launcher
from guanheng_manager.state import Store, private_root, write, read
from guanheng_manager.user_auth import IDLE, UserAuth, key, set_account

OPERATOR = 'integration-test'
PASSWORD = 'dummy test credential one'


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def call(port, path, data=None, session=None, method=None, origin=None, expect=200,
         *, extra=None, return_headers=False):
    conn = HTTPConnection('127.0.0.1', port, timeout=32)
    try:
        headers = {'Content-Type': 'application/json', 'Origin': origin or f'http://127.0.0.1:{port}'}
        if session:
            cookie, csrf = session
            headers.update(Cookie=cookie, **{'X-Guanheng-CSRF': csrf})
        headers.update(extra or {})
        conn.request(method or ('POST' if data is not None else 'GET'), path,
                     json.dumps(data).encode() if data is not None else None, headers)
        reply = conn.getresponse()
        body = reply.read()
        assert reply.status == expect, (path, reply.status, body[:320])
        result = json.loads(body) if 'application/json' in reply.getheader('Content-Type', '') else body
        return (result, reply.headers) if return_headers else result
    finally:
        conn.close()


def sign_in(port, password=PASSWORD):
    challenge, headers = call(port, '/v1/auth/challenge', return_headers=True)
    pending = headers['Set-Cookie'].split(';', 1)[0], challenge['csrf']
    assert challenge['configured']
    result, headers = call(port, '/v1/auth/login', {'username': OPERATOR, 'password': password},
                           pending, return_headers=True)
    cookie = next(value for value in headers.get_all('Set-Cookie') if value.startswith('guanheng_user='))
    assert 'HttpOnly' in cookie and 'SameSite=strict' in cookie
    return cookie.split(';', 1)[0], result['csrf']


def test_auth_challenge_and_idle_expiry(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from guanheng_manager import user_auth

    clock = SimpleNamespace(now=10)
    monkeypatch.setattr(user_auth, 'monotonic', lambda: clock.now)
    account = tmp_path / 'operator.json'
    auth = UserAuth(account, 'http://127.0.0.1:19120')
    cookie, proof = auth.challenge()
    with pytest.raises(HTTPException) as unconfigured:
        auth.login(cookie, proof, OPERATOR, PASSWORD, '')
    assert unconfigured.value.status_code == 503
    set_account(account, OPERATOR, PASSWORD)
    assert PASSWORD not in account.read_text()
    with pytest.raises(HTTPException) as replay:
        auth.login(cookie, proof, OPERATOR, PASSWORD, '')
    assert replay.value.status_code == 403
    token, _ = auth.login(*auth.challenge(), OPERATOR, PASSWORD, '')
    clock.now += IDLE - 1
    assert auth.get(key(token)) is not None
    clock.now += 1
    assert auth.get(key(token), touch=True) is None


def test_gateway_observation_uses_elapsed_time_when_wall_clock_changes(monkeypatch):
    from guanheng_manager import service

    clock = SimpleNamespace(wall=1700000000, elapsed=12.)
    monkeypatch.setattr(service, 'time', lambda: clock.wall)
    monkeypatch.setattr(service, 'monotonic', lambda: clock.elapsed)
    manager = service.Manager.__new__(service.Manager)
    manager.store = SimpleNamespace(current=lambda: (1, {}), connection=lambda *_: None)
    manager.mock = False
    manager.service_status = lambda _config: {}
    original = manager.refresh_runtime()
    clock.wall -= 3600
    recent = manager.deployment_status()
    assert recent['gateways'] == original
    assert recent['gateway_observed_at'] == '2023-11-14T22:13:20+00:00'
    clock.elapsed += 60
    stale = manager.deployment_status()
    assert stale['gateway_observed_at'] is None
    assert all(role['state'] == 'unknown' for role in stale['gateways'].values())


def test_one_file(tmp_path):
    adapter_imports()
    store = Store(tmp_path)
    version = initialize_settings(store)
    data = read(store.settings_path)
    assert 'wt_credentials_file' not in data and 'connections' not in data
    data['server_port'] = 18121
    data['observation']['max_workers'] = 2
    write(store.settings_path, data)
    with pytest.raises(ValueError, match='外部修改'):
        store.publish(store.current()[1], version)
    assert initialize_settings(store) == version + 1
    assert initialize_settings(store) == version + 1
    assert store.current()[1]['web_port'] == 18121
    assert read(Path(store.current()[1]['observation_config']))['max_workers'] == 2
    write(store.settings_path, data | {'server_port': 8080})
    with pytest.raises(ValueError):
        initialize_settings(store)
    assert store.current()[0] == version + 1


def test_strategy_generation_advances_until_loaded_web_settings_change(tmp_path, monkeypatch):
    from guanheng_manager.preflight import Conflict
    from guanheng_manager.server import application, control
    from guanheng_manager.service import Manager
    from fastapi import HTTPException
    from guanheng_app import app as web

    adapter_imports()
    store = Store(tmp_path)
    version = initialize_settings(store)
    manager = Manager(store, private_root(tmp_path, True), mock=True, server_version=version)
    for key in manager.web_env(version):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(web, 'create_app', lambda **kwargs: kwargs)
    monkeypatch.setattr(manager.preflight, 'submit', lambda payload: payload['config_version'])
    callbacks = application(manager)
    active_version, preflight = callbacks['strategy_config_version'], callbacks['strategy_preflight']
    assert active_version() == version
    saved = control(manager, 'PUT', '/api/config', {'config': {'theme': 'dark'}, 'version': version})
    assert saved == {'version': version + 1, 'web_restart_required': False}
    assert active_version() == preflight({'config_version': version + 1}, monotonic() + 3) == version + 1
    with pytest.raises(HTTPException, match='受管配置已变化，请重新预览'):
        preflight({'config_version': version}, monotonic() + 3)

    def rejected_submission(payload):
        raise payload['error']

    monkeypatch.setattr(manager.preflight, 'submit', rejected_submission)
    for error, detail in (
        (Conflict('账户持仓或资金变化，请重新预览'), '账户持仓或资金变化，请重新预览'),
        (Conflict('仿真账户可分配资金不足'), '仿真账户可分配资金不足'),
        (OSError('private path'), '策略授权或目标核对失败，请重新预览'),
    ):
        with pytest.raises(HTTPException) as refused:
            preflight({'config_version': version + 1, 'error': error}, monotonic() + 3)
        assert refused.value.status_code == 409 and refused.value.detail == detail

    saved = control(manager, 'PUT', '/api/config', {
        'config': {'backtest_archive_root': str(tmp_path / 'other')}, 'version': version + 1})
    assert saved == {'version': version + 2, 'web_restart_required': True}
    assert control(manager, 'GET', '/api/config', {})['web_restart_required'] is True
    assert active_version() is None
    with pytest.raises(HTTPException, match='重启 Guanheng Server'):
        preflight({'config_version': version + 2}, monotonic() + 3)
    assert application(manager)['strategy_config_version']() == version + 2


def test_server_restart_and_services(tmp_path):
    adapter_imports()
    store, private = Store(tmp_path), private_root(tmp_path, True)
    v, config = store.current()
    backend = port()
    assets = tmp_path / 'frontend'
    assets.mkdir()
    (assets / 'index.html').write_text('<title>Guanheng login</title>')
    store.publish(config | dict(collection_enabled=True, web_port=backend, wt_monitor_port=port(),
                                static_directory=str(assets)), v)
    set_account(private / 'operator.json', OPERATOR, PASSWORD)
    app = Launcher(store, private, True)
    assert set(app.guardian.units) == {'web'}
    app.start()
    try:
        def connect():
            limit = monotonic()+20
            while app.status()['server']['state'] != 'ready':
                if monotonic() > limit:
                    pytest.fail(app.log()[-1400:])
                sleep(.15)
            assert app.web_url() == f'http://127.0.0.1:{backend}/'
            return sign_in(backend)
        session = connect()
        assert b'Guanheng login' in call(backend, '/management')
        call(backend, '/admin/', session=session, expect=307)
        def admin(path, data=None, **kwargs):
            return call(backend, '/admin/api/' + path, data, session, **kwargs)
        assert call(backend, '/health', session=session)['status'] == 'ok'
        for path in ('/v1/ui/capabilities', '/v1/ui/market-observation/status',
                     '/v1/market-observation/status', '/v1/ui/native-wt/channel-stream',
                     '/admin/api/status', '/admin/api/diagnostics'):
            call(backend, path, expect=401, extra={'X-Guanheng-Session': 'obsolete-ticket'})
        call(backend, '/admin/api/system/ticket', {}, session, expect=404)
        call(backend, '/internal/server-ready', session=session, expect=404)
        internal = read(private / 'server-ready.json')['port']
        assert internal != backend
        call(internal, '/internal/server-ready', session=session, expect=403)
        call(internal, '/management', session=session, expect=404)
        call(internal, '/v1/ui/capabilities', session=session, expect=404)
        call(backend, '/v1/ui/capabilities', session=session, extra={'Host': 'other.invalid'}, expect=400)
        call(backend, '/admin/api/services/all/start', {}, session, extra={'X-Guanheng-CSRF': ''}, expect=403)
        call(backend, '/admin/api/services/all/start', {}, expect=401)
        admin('services/all/start', {}, origin='http://other.invalid', expect=403)
        admin('services/web/stop', {}, expect=400)
        admin('services/all/start', {})
        def ready():
            for _ in range(70):
                rows = admin('status')['services']
                assert set(rows) == {'collection', 'wt_monitor', 'observation'}
                if all(r['state'] == 'ready' for r in rows.values()):
                    return {s:r['pid'] for s,r in rows.items()}
                sleep(.2)
            pytest.fail(str(rows))
        pids = ready()
        overview = call(backend, '/v1/ui/operations/status', session=session)
        assert overview['read_only'] is True
        assert overview['deployment']['services'] == {
            name: {'state': 'ready'} for name in ('web', 'collection', 'wt_monitor', 'observation')}
        assert set(overview['deployment']['gateways']) == {'business', 'strategy', 'fullpush'}
        assert all(item == {'state': 'unconfigured'} for item in overview['deployment']['gateways'].values())
        assert overview['deployment']['gateway_observed_at']
        with pytest.raises(ValueError, match='请先停止'):
            app.save_port(port(), app.status()['version'])
        app.stop_server()
        app.start_server()
        new_session = connect()
        admin('status', expect=401)
        session = new_session
        assert ready() == pids
        if os.name != 'nt':
            child = app.guardian.units['web'].process
            child.kill()
            child.wait(timeout=5)
            for _ in range(60):
                if app.status()['server']['pid'] != child.pid:
                    break
                sleep(.1)
            session = connect()
            assert app.status()['server']['pid'] != child.pid
            assert ready() == pids
        settings = admin('config')
        assert settings['config']['allow_group_control'] is True
        settings['config']['allow_group_control'] = False
        settings['config']['observation']['overlap_days'] = 8
        admin('config', settings, method='PUT')
        assert admin('config')['config']['allow_group_control'] is False
        assert read(store.settings_path)['observation']['overlap_days'] == 8
        assert admin('services/observation/stop', {})['stopped']
        admin('services/observation/start', {})
        assert ready()['observation'] != pids['observation']
        assert admin('system/exit/prepare', {'close':True})['state'] == 'prepared'
        assert admin('system/exit/continue', {})['state'] == 'completed'
        assert all(r['state'] == 'stopped' for r in admin('status')['services'].values())
        assert admin('status')['exit']['state'] == 'resumed'
        assert app.status()['server']['state'] == 'ready'
        second_browser = sign_in(backend)
        call(backend, '/v1/auth/logout', {}, session)
        admin('status', expect=401)
        assert call(backend, '/admin/api/status', session=second_browser)['mock']
        call(backend, '/v1/auth/password', {'current_password': 'wrong', 'new_password': PASSWORD + '2'},
             second_browser, expect=403)
        call(backend, '/v1/auth/password', {'current_password': PASSWORD, 'new_password': PASSWORD + '2'},
             second_browser)
        call(backend, '/v1/auth/session', session=second_browser, expect=401)
        latest = sign_in(backend, PASSWORD + '2')
        concurrent = sign_in(backend, PASSWORD + '2')
        call(backend, '/v1/auth/logout-all', {}, latest)
        call(backend, '/v1/auth/session', session=latest, expect=401)
        call(backend, '/v1/auth/session', session=concurrent, expect=401)
    finally:
        app.tray_exit()
        app.close()
        # 仅回收该测试根目录内登记的子进程。
        guard = Guardian(tmp_path, private, None, None, (), services=('collection','observation','wt_monitor'))
        for name in guard.units:
            guard.stop(name, timeout=3)
