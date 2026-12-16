"""隔离的进程和代理状态样本，供本机验证。"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import hmac
import os
from pathlib import Path
import signal
from threading import Event, Thread
from time import time

from .state import encode, read, write


def runtime_info(config, _stubs):
    config = Path(config)
    role = config.parents[1].name
    override = config.parents[3] / 'cache/mock-runtime.json'
    if override.exists():
        value = read(override).get(role)
        if value is not None:
            return value
    fullpush = role == 'fullpush'
    result = {'api_version': 2, 'role': 'fullpush' if fullpush else 'business',
              'capabilities': ['runtime_info', 'bound_commands'],
              'proxy_build': 'mock', 'agent_ready': True, 'server_time_ms': int(time() * 1000),
              'process_generation': 'mock-generation-1', 'source_id': 'mock-source'}
    if not fullpush:
        result['account'] = {'binding_id': 'mock-binding', 'account_environment': 'simulated',
                             'active_trade_route': 'local_paper', 'route_epoch': 1,
                             'paper_ledger_generation': 'mock-paper-generation',
                             'route_committed': True, 'writes_enabled': role == 'strategy'}
    return result


def run(argv):
    name, root_path, _folder, port = argv
    root = Path(root_path)
    stopped = Event()
    server = None

    def stop(_signum, _frame):
        stopped.set()
        if server:
            Thread(target=server.shutdown, daemon=True).start()

    for signum in (signal.SIGINT, signal.SIGTERM, *([signal.SIGBREAK] if os.name == 'nt' else [])):
        signal.signal(signum, stop)
    if name not in {'web', 'wt_monitor'}:
        while not stopped.wait(0.2):
            pass
        return 0

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_method(self, method):
            status, response = 200, {'status': 'ok'}
            if self.path != '/health':
                value = Path(os.environ['GUANHENG_WEB_TOKEN_FILE']).read_text(encoding='ascii').strip()
                if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + value):
                    status = 403
                else:
                    drain = root / 'cache/mock-drain.json'
                    inventory = root / 'cache/mock-activity.json'
                    data = read(inventory) if inventory.exists() else {}
                    lock = read(drain) if drain.exists() else {'active_drain_id': None, 'drain_started_at': None}
                    if self.path.startswith('/internal/drain/'):
                        current = lock['active_drain_id']
                        requested = self.path.rsplit('/', 1)[-1]
                        if method == 'PUT' and current in (None, requested):
                            lock = {'active_drain_id': requested, 'drain_started_at': lock['drain_started_at'] or int(time())}
                            write(drain, lock)
                        elif method == 'DELETE' and current == requested:
                            drain.unlink(missing_ok=True)
                            lock = {'active_drain_id': None, 'drain_started_at': None}
                        else:
                            status = 409
                    elif self.path != '/internal/activity' or method != 'GET':
                        status = 404
                    response = {'active_strategies': [], 'backtest_tasks': [], 'pending_operations': [],
                                'observed_at': int(time()), 'complete': True, **data, **lock}
            raw = encode(response)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self.handle_method('GET')

        def do_PUT(self):
            self.handle_method('PUT')

        def do_DELETE(self):
            self.handle_method('DELETE')

    server = HTTPServer(('127.0.0.1', int(port)), MockHandler)
    with server:
        server.serve_forever(poll_interval=.25)
    return 0
