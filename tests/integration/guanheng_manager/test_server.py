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
from guanheng_manager.state import PUBLIC_ACCESS_DEFAULTS, Store, encode, private_root, write, read, validate
from guanheng_manager.user_auth import IDLE, UserAuth, key, set_account

OPERATOR = 'integration-test'
PASSWORD = 'dummy test credential one'


def test_refresh_retries_after_database_lock():
    import sqlite3
    from threading import Lock
    from unittest.mock import Mock
    from guanheng_manager.service import Manager

    manager = Mock(mutation=Lock())
    manager.stop_refresh.is_set.side_effect = [False, False, True]
    manager.refresh_runtime.side_effect = [sqlite3.OperationalError('locked'), None]
    Manager._refresh(manager)
    assert manager.refresh_runtime.call_count == 2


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


def sign_in(port, password=PASSWORD, *, origin=None, extra=None):
    secure = bool(origin and origin.startswith('https://'))
    challenge, headers = call(port, '/v1/auth/challenge', return_headers=True, origin=origin, extra=extra)
    assert ('; Secure' in headers['Set-Cookie']) == secure
    pending = headers['Set-Cookie'].split(';', 1)[0], challenge['csrf']
    assert challenge['configured']
    result, headers = call(port, '/v1/auth/login', {'username': OPERATOR, 'password': password},
                           pending, return_headers=True, origin=origin, extra=extra)
    cookie = next(value for value in headers.get_all('Set-Cookie') if value.startswith('guanheng_user='))
    assert 'HttpOnly' in cookie and 'SameSite=strict' in cookie
    assert ('; Secure' in cookie) == secure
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


def test_public_auth_limits_preserve_local_login(tmp_path):
    from fastapi import HTTPException

    account = tmp_path / 'operator.json'
    set_account(account, OPERATOR, PASSWORD)
    auth = UserAuth(account, 'http://127.0.0.1:19120')
    public = 'https://guanheng.example.test'
    local_challenge = auth.challenge()
    for _ in range(257):
        auth.challenge(origin=public)
    previous = ''
    for _ in range(8):
        previous, _ = auth.login(*auth.challenge(origin=public), OPERATOR, PASSWORD, previous, origin=public)
    with pytest.raises(HTTPException) as limited:
        auth.login(*auth.challenge(origin=public), OPERATOR, PASSWORD, previous, origin=public)
    assert limited.value.status_code == 429
    _, session = auth.login(*local_challenge, OPERATOR, PASSWORD, '')
    assert session.origin == auth.origin


def test_managed_remote_controls_require_session_and_csrf(tmp_path, monkeypatch):
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from guanheng_app.app import create_app
    from guanheng_app.backtest_jobs import BacktestJobs
    from guanheng_app.settings import ConsoleSettings
    from guanheng_app.strategy_control import StrategyControl
    from guanheng_app.strategy_groups import Groups
    from guanheng_manager.user_auth import auth_routes, UserAccessMiddleware

    origin = 'https://guanheng.test'
    account = tmp_path / 'operator.json'
    set_account(account, OPERATOR, PASSWORD)
    auth = UserAuth(account, origin)
    settings = ConsoleSettings(backtest_archive_root=str(tmp_path / 'runs'))
    app = create_app(settings, authentication=auth_routes(auth),
                     access_middleware=(UserAccessMiddleware, dict(auth=auth, internal_port=None)))
    calls = []

    def mark(operation, job):
        calls.append((operation, str(job)))
        return {'key': str(job)}

    monkeypatch.setattr(BacktestJobs, 'start', lambda self, job, body: mark('submit', job))
    monkeypatch.setattr(BacktestJobs, 'cancel', lambda self, job: mark('cancel', job))
    monkeypatch.setattr(Groups, 'primary', lambda self: 'demo')
    monkeypatch.setattr(Groups, 'save', lambda self, group, revision, body: mark('save', group))
    monkeypatch.setattr(StrategyControl, 'submit', lambda self, body, session: mark(body.action, body.group_id))
    job = str(uuid4())
    path = '/v1/ui/backtest-jobs/' + job
    body = {'strategy': 'dual_thrust_etf', 'start': '2019-01-02', 'end': '2019-01-08'}
    groups_path = '/v1/ui/strategy-control/groups'
    group = {'name': 'Demo group', 'strategy': 'dual_thrust_etf'}
    operation = {'group_id': 'demo', 'action': 'start', 'operation_id': str(uuid4()), 'strategy': 'dual_thrust_etf'}
    repair = '/v1/ui/market-observation/data-repair'
    with TestClient(app, base_url=origin, client=('192.0.2.10', 50123)) as client:
        assert client.put(path, json=body, headers={'Origin': origin}).status_code == 401
        assert client.get(groups_path).status_code == 401
        challenge = client.get('/v1/auth/challenge').json()
        login = client.post('/v1/auth/login', json={'username': OPERATOR, 'password': PASSWORD},
                            headers={'Origin': origin, 'X-Guanheng-CSRF': challenge['csrf']})
        assert login.status_code == 200
        headers = {'Origin': origin, 'X-Guanheng-CSRF': login.json()['csrf']}
        assert client.put(path, json=body, headers={'Origin': origin}).status_code == 403
        assert client.put(path, json=body, headers={**headers, 'Origin': 'https://other.test'}).status_code == 403
        assert client.get(groups_path).json() == {'slots': [], 'groups': {}}
        assert client.put(groups_path + '/demo', json=group, headers={'Origin': origin}).status_code == 403
        assert client.post('/v1/ui/strategy-control', json=operation,
                           headers=headers | {'Origin': 'https://other.test'}).status_code == 403
        assert client.post(repair, headers={'Origin': origin}).status_code == 403
        assert not calls
        assert client.put(groups_path + '/demo', json=group, headers=headers).json() == {'key': 'demo'}
        assert client.post('/v1/ui/strategy-control', json=operation, headers=headers).json() == {'key': 'demo'}
        assert client.put(path, json=body, headers=headers).json() == {'key': job}
        assert client.post('/v1/ui/backtest-tasks/' + job + '/cancel', json={}, headers=headers).json() == {'key': job}
        assert calls == [('save', 'demo'), ('start', 'demo'), ('submit', job), ('cancel', job)]
        with monkeypatch.context() as patch:
            patch.setattr(app.state, 'observation_owner', SimpleNamespace(trigger_repair=lambda: {'accepted': True}))
            repair_result = client.post(repair, headers=headers)
        assert repair_result.status_code == 202
        assert repair_result.json() == {'accepted': True}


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
    # 模拟升级前的版本库和用户配置。
    archived = store.current()[1]
    for field in PUBLIC_ACCESS_DEFAULTS:
        archived.pop(field)
        data.pop(field)
    with store.connect() as db:
        db.execute('UPDATE versions SET body=? WHERE version=?', (encode(archived), version))
    write(store.settings_path, data)
    assert initialize_settings(store) == version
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


@pytest.mark.parametrize('origin', ['http://guanheng.example.com', 'https://localhost', 'https://127.0.0.2',
                                   'https://[::1]', 'https://user@guanheng.example.com', 'https://example.com/api',
                                   'https://example.com?', 'https://example.com#', 'https://example.com:65536'])
def test_public_origin_requires_an_https_origin(tmp_path, origin):
    with pytest.raises(ValueError, match='public_origin'):
        validate({'public_origin': origin}, tmp_path)


def test_public_proxy_and_local_login(tmp_path):
    adapter_imports()
    store, private = Store(tmp_path), private_root(tmp_path, True)
    initialize_settings(store)
    version, config = store.current()
    local_port, proxy_port, monitor_port = port(), port(), port()
    local_origin, origin = f'http://127.0.0.1:{local_port}', 'https://guanheng.example.test:8443'
    public_host = {'Host': 'guanheng.example.test:8443'}
    static = tmp_path / 'web'
    static.mkdir()
    (static / 'index.html').write_text('<html>Guanheng Web</html>', encoding='utf-8')
    store.publish(config | dict(web_port=local_port, wt_monitor_port=monitor_port, static_directory=str(static)), version)
    data = read(store.settings_path) | {'public_origin': 'HTTPS://GUANHENG.EXAMPLE.TEST:8443/'}
    write(store.settings_path, data | {'public_proxy_port': local_port})
    with pytest.raises(ValueError, match='public_proxy_port'):
        initialize_settings(store)
    write(store.settings_path, data | {'public_proxy_port': proxy_port})
    set_account(private / 'operator.json', OPERATOR, PASSWORD)
    launcher = Launcher(store, private, True)
    launcher.start()
    try:
        limit = monotonic() + 20
        while launcher.status()['server']['state'] != 'ready':
            if monotonic() > limit:
                pytest.fail(launcher.log()[-1400:])
            sleep(.15)
        assert launcher.web_url() == local_origin + '/'
        local = sign_in(local_port)
        remote = sign_in(proxy_port, origin=origin, extra=public_host)
        status = '/v1/auth/session'
        assert call(local_port, status, session=local)['username'] == OPERATOR
        assert call(proxy_port, status, session=remote, extra=public_host)['username'] == OPERATOR
        assert call(local_port, status, session=local)['management_available'] is True
        assert call(proxy_port, status, session=remote, extra=public_host)['management_available'] is True
        call(local_port, status, session=remote, expect=401)
        call(proxy_port, status, session=local, extra=public_host, expect=401)
        call(local_port, status, session=local, extra=public_host, expect=400)
        call(proxy_port, status, extra={'Host': f'127.0.0.1:{local_port}',
                                       'X-Forwarded-Host': public_host['Host'], 'X-Forwarded-Proto': 'https'}, expect=400)

        challenge, headers = call(local_port, '/v1/auth/challenge', return_headers=True)
        pending = headers['Set-Cookie'].split(';', 1)[0], challenge['csrf']
        call(proxy_port, '/v1/auth/login', {'username': OPERATOR, 'password': PASSWORD}, pending,
             origin=origin, extra=public_host, expect=403)
        call(proxy_port, '/v1/auth/activity', {}, remote, origin=local_origin, extra=public_host, expect=403)
        call(proxy_port, '/v1/auth/activity', {}, remote, origin=origin,
             extra=public_host | {'X-Guanheng-CSRF': ''}, expect=403)
        # 个人观察写入还会检查应用看到的 URL 协议。空对象会通过同源检查并在参数校验处返回 422。
        call(proxy_port, '/v1/ui/watchlists/default', {}, remote, method='PUT', origin=origin,
             extra=public_host | {'X-Forwarded-Proto': 'http'}, expect=422)
        assert b'Guanheng Web' in call(proxy_port, '/management?tab=security', extra=public_host)
        for path in ('/management/unknown', '/internal/server-ready', '/admin/api/system/ticket'):
            call(proxy_port, path, session=remote, extra=public_host, expect=404)
        call(proxy_port, '/admin/api/status', extra=public_host, expect=401)
        call(proxy_port, '/admin/api/status', session=remote, extra=public_host)
        settings = call(local_port, '/admin/api/config', session=local)
        assert settings['config']['public_origin'] == origin
        assert settings['web_restart_required'] is False
        assert call(proxy_port, '/admin/api/config', session=remote, extra=public_host) == settings
        groups = '/v1/ui/strategy-control/groups'
        assert call(proxy_port, groups, session=remote, origin=origin, extra=public_host) == call(
            local_port, groups, session=local)
        update = {'version': settings['version'], 'config': {'public_origin': ''}}
        call(proxy_port, '/admin/api/config', update, remote, method='PUT', origin=origin,
             extra=public_host | {'X-Guanheng-CSRF': ''}, expect=403)
        saved = call(proxy_port, '/admin/api/config', update, remote, method='PUT', origin=origin, extra=public_host)
        assert saved['web_restart_required'] is True
        call(proxy_port, '/v1/auth/logout-all', {}, remote, origin=origin, extra=public_host)
        call(local_port, status, session=local, expect=401)
        call(proxy_port, status, session=remote, extra=public_host, expect=401)
    finally:
        try:
            launcher.tray_exit()
        finally:
            launcher.close()


def test_strategy_generation_advances_until_loaded_web_settings_change(tmp_path, monkeypatch):
    from guanheng_manager.server import application, control
    from guanheng_manager.service import Manager
    from guanheng_app import app as web

    adapter_imports()
    store = Store(tmp_path)
    version = initialize_settings(store)
    manager = Manager(store, private_root(tmp_path, True), mock=True, server_version=version)
    for key, value in manager.web_env(version).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(web, 'create_app', lambda **kwargs: kwargs)
    callbacks = application(manager)
    assert 'strategy_preflight' not in callbacks
    active_version = callbacks['strategy_config_version']
    assert active_version() == version
    saved = control(manager, 'PUT', '/api/config', {'config': {'theme': 'dark'}, 'version': version})
    assert saved == {'version': version + 1, 'web_restart_required': False}
    assert active_version() == version + 1

    saved = control(manager, 'PUT', '/api/config', {
        'config': {'backtest_archive_root': str(tmp_path / 'other')}, 'version': version + 1})
    assert saved == {'version': version + 2, 'web_restart_required': True}
    assert control(manager, 'GET', '/api/config', {})['web_restart_required'] is True
    assert active_version() is None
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
