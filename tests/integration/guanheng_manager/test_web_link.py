"""Start the real managed ASGI server with no trading or QMT connection."""
import socket
from http.client import HTTPConnection
import sys
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng_manager'))

from guanheng_manager.connections import adapter_imports
from guanheng_manager.guardian import loopback_http, RequestError
from guanheng_manager.service import Manager
from guanheng_manager.state import Store, private_root, read, write


def test_web_service_drain_roundtrip(tmp_path):
    adapter_imports()
    store = Store(tmp_path / 'deploy')
    version, config = store.current()
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    config.update(web_python=sys.executable, web_port=port)
    store.publish(config, version)
    manager = Manager(store, private_root(store.root, True))
    manager.port = config['manager_port']
    version, _ = store.current()
    settings = store.config / str(version) / 'guanheng.local.json'
    write(settings, read(settings) | dict(backtest_archive_root=str(tmp_path / 'archive')))
    token = manager.web_token
    log = store.root / 'logs/web.log'
    manager.guardian.start('web')
    manager.guardian.tick('web')
    web = manager.guardian.units['web'].process
    assert web is not None, manager.guardian.snapshot()
    try:
        end = monotonic() + 12
        while True:
            assert web.poll() is None and monotonic() < end, log.read_text(errors='replace')
            try:
                loopback_http(port, 'GET', '/health')
                break
            except OSError:
                sleep(.05)
        with pytest.raises(RequestError) as err:
            loopback_http(port, 'GET', '/internal/activity', manager.manager_token)
        assert err.value.status == 403
        for header in ('Origin', 'Referer', 'Sec-Fetch-Mode', 'Sec-Fetch-Site', 'Sec-Fetch-Dest',
                       'Sec-Fetch-User', 'Cookie'):
            conn = HTTPConnection('127.0.0.1', port, timeout=3)
            try:
                conn.request('PUT', '/internal/drain/'+uuid4().hex,
                             headers={'Authorization': 'Bearer '+token, header: 'test'})
                assert conn.getresponse().status == 403
            finally:
                conn.close()
        assert loopback_http(port, 'GET', '/internal/activity', token)['complete']
        key = uuid4().hex
        assert loopback_http(port, 'PUT', '/internal/drain/'+key, token)['active_drain_id'] == key
        with pytest.raises(RequestError) as err:
            loopback_http(port, 'DELETE', '/internal/drain/'+uuid4().hex, token)
        assert err.value.status == 409
        assert loopback_http(port, 'DELETE', '/internal/drain/'+key, token)['active_drain_id'] is None
        catalog = loopback_http(port, 'GET', '/v1/ui/strategy-catalog')
        assert {row['strategy_id'] for row in catalog['strategies']} >= {'resonance_v1','dual_thrust_etf','hft_if'}
        assert manager.exit('prepare')['state'] == 'prepared'
        assert manager.exit('continue')['state'] == 'completed', log.read_text(errors='replace')
        assert web.poll() is not None
        with pytest.raises(OSError):
            loopback_http(port, 'GET', '/health', timeout=1)
    finally:
        if web.poll() is None:
            manager.guardian.stop('web', timeout=5)
