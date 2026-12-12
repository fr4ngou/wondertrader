"""仅环回的管理控制台、一次性票据与服务身份入口。"""

from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import hmac
import json
from secrets import token_urlsafe
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from .guardian import RequestError
from .preflight import Conflict
from .state import ROLES, SERVICES, encode, read, write


ASSETS = Path(__file__).with_name('web')
STATIC = {'/': ('index.html', 'text/html'), '/manager.js': ('manager.js', 'application/javascript'),
          '/manager.css': ('manager.css', 'text/css')}
BROWSER_HEADERS = ('Origin', 'Referer', 'Cookie', 'Sec-Fetch-Site', 'Sec-Fetch-Mode', 'Sec-Fetch-Dest', 'Sec-Fetch-User')


class Tickets:
    def __init__(self):
        self.lock = Lock()
        self.pending, self.sessions = {}, {}

    def _prune(self):
        now = monotonic()
        for entries in (self.pending, self.sessions):
            for value, expires in tuple(entries.items()):
                if expires <= now:
                    del entries[value]
            while len(entries) >= 128:
                del entries[next(iter(entries))]

    def mint(self):
        with self.lock:
            self._prune()
            value = token_urlsafe(36)
            self.pending[value] = monotonic() + 60
            return value

    def exchange(self, ticket):
        with self.lock:
            self._prune()
            if not isinstance(ticket, str) or self.pending.pop(ticket, None) is None:
                raise PermissionError('本机票据无效或已过期')
            session = token_urlsafe(36)
            self.sessions[session] = monotonic() + 43200
            return session

    def allowed(self, session):
        with self.lock:
            return self.sessions.get(session, 0) > monotonic()


def portable(config):
    return {'schema': 'guanheng.manager.config.v3',
            'data': {key: value for key, value in config.items() if key not in {'connections', 'wt_credentials_file'}}}


def public_config(store):
    version, config = store.current()
    return {'version': version, 'config': config}


def diagnostics(app):
    output = BytesIO()
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('runtime.json', encode({'services': app.guardian.snapshot(), 'upstreams': app.upstreams,
                                                 'configuration_version': app.store.current()[0]}))
        for name in SERVICES:
            path = app.store.root / 'logs' / f'{name}.log'
            if path.is_file():
                archive.writestr(f'logs/{name}.log', log_tail(app, name))
    return output.getvalue()


def log_tail(app, name):
    if name not in SERVICES:
        raise ValueError('未知服务')
    path = app.store.root / 'logs' / f'{name}.log'
    if not path.is_file():
        return ''
    with path.open('rb') as stream:
        stream.seek(max(path.stat().st_size - 32768, 0))
        excerpt = stream.read(32768).decode('utf-8', 'replace')
    for value in (app.manager_token, app.web_token, app.wake_token):
        excerpt = excerpt.replace(value, '[redacted]')
    return excerpt


class ManagerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, app):
        self.app = app
        self.tickets = Tickets()
        super().__init__(('127.0.0.1', port), Handler)
        self.host = f'127.0.0.1:{self.server_port}'
        self.origin = f'http://{self.host}'
        app.port = self.server_port

    def open_url(self):
        return self.origin + '/#ticket=' + self.tickets.mint()


class Handler(BaseHTTPRequestHandler):
    server_version = 'GuanhengManager'
    sys_version = ''

    def log_message(self, *args):
        return

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_PUT(self):
        self.dispatch('PUT')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def reply(self, status, payload, content_type='application/json', headers=None):
        raw = encode(payload) if content_type == 'application/json' else payload
        self.send_response(status)
        self.send_header('Content-Type', content_type if content_type == 'application/zip' else content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('请提交已知长度的 JSON 对象')
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 < size <= 131072 or self.headers.get_content_type() != 'application/json':
            raise ValueError('请提交 JSON 对象（最大 128 KiB）')
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError('请求数据必须是 JSON 对象')
        return data

    def service_auth(self, expected):
        auth = self.headers.get_all('Authorization') or []
        if (len(auth) != 1 or any(name in self.headers for name in BROWSER_HEADERS)
                or not hmac.compare_digest(auth[0].encode('utf-8'), f'Bearer {expected}'.encode('ascii'))):
            raise PermissionError('本机服务身份无效')

    def origin_auth(self, method):
        origins = self.headers.get_all('Origin') or []
        if (origins and origins != [self.server.origin]) or (method != 'GET' and not origins):
            raise PermissionError('请求来源无效')
        if self.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}:
            raise PermissionError('请求来源无效')

    def browser_auth(self):
        try:
            values = SimpleCookie(self.headers.get('Cookie', ''))
        except CookieError:
            raise PermissionError('本机会话无效') from None
        cookie = values.get('ghm_session')
        if cookie is None or not self.server.tickets.allowed(cookie.value):
            raise PermissionError('请从管理器重新打开控制台')

    def dispatch(self, method):
        self.connection.settimeout(10)
        try:
            if self.client_address[0] != '127.0.0.1' or self.headers.get_all('Host') != [self.server.host]:
                raise PermissionError('仅允许本机控制台')
            uri = urlsplit(self.path)
            if uri.netloc or uri.query or uri.fragment or not uri.path.startswith('/'):
                raise ValueError('请求路径无效')
            route = uri.path
            app = self.server.app
            if method == 'GET' and route in STATIC:
                file, mime = STATIC[route]
                self.reply(200, (ASSETS / file).read_bytes(), mime)
                return
            if route in ('/internal/strategy-preflight', '/api/system/wake') and method == 'POST':
                wake = route.endswith('/wake')
                self.service_auth(app.wake_token if wake else app.manager_token)
                if wake:
                    if self.headers.get('Content-Length', '0') != '0':
                        requested = self.body()
                        if requested.keys() - {'web', 'wt_monitor'}:
                            raise ValueError('仅可唤醒基础服务')
                        with app.mutation:
                            for name, port in requested.items():
                                if port != app.port_for(name) or app.intent().get('state') in {'prepared', 'waiting', 'stopping'}:
                                    raise Conflict('管理器当前配置或退出状态不允许启动此服务')
                            for name in requested:
                                app.guardian.start(name)
                    app.wake()
                    self.reply(200, {'opened': True})
                else:
                    with app.mutation:
                        if app.intent().get('state') in {'prepared', 'waiting', 'stopping'}:
                            raise Conflict('计划退出期间暂停策略预检')
                        self.reply(200, app.preflight.submit(self.body()))
                return
            self.origin_auth(method)
            if route == '/api/system/ticket' and method == 'POST':
                session = self.server.tickets.exchange(self.body().get('ticket'))
                self.reply(200, {'authenticated': True},
                           headers={'Set-Cookie': f'ghm_session={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200'})
                return
            self.browser_auth()
            if method == 'GET' and route == '/api/diagnostics':
                self.reply(200, diagnostics(app), 'application/zip',
                           {'Content-Disposition': 'attachment; filename="guanheng-manager-diagnostics.zip"'})
                return
            result = self.browser(method, route)
            self.reply(200, result)
            if app.closing.is_set():
                Thread(target=self.server.shutdown, daemon=True).start()
        except PermissionError as error:
            self.reply(403, {'detail': str(error)})
        except Conflict as error:
            self.reply(409, {'detail': str(error)})
        except (ValueError, KeyError, TypeError) as error:
            self.reply(400, {'detail': str(error)})
        except RequestError:
            self.reply(503, {'detail': '本机受管服务状态未知，请核实运行日志'})
        except (OSError, RuntimeError, ImportError):
            self.reply(503, {'detail': '本机服务状态不可用，请检查配置及日志'})

    def browser(self, method, route):
        app = self.server.app
        store = app.store
        if method == 'GET':
            if route == '/api/status':
                return {'services': app.guardian.snapshot(), 'upstreams': app.upstreams,
                        'exit': {'state': app.intent().get('state', 'idle')},
                        'web_url': f'http://127.0.0.1:{app.port_for("web")}', 'mock': app.mock}
            if route == '/api/config':
                return public_config(store)
            if route == '/api/config/export':
                return portable(store.current()[1])
            if route == '/api/system/autostart':
                from .desktop import autostart_status
                return autostart_status(app)
            if route == '/api/collection/receipts':
                pending = []
                cfg = store.current()[1]
                directory = Path(cfg['archive_receipts_dir'] or Path(cfg['storage_root']) / 'history')
                for path in sorted(directory.glob('qmt-archive-*.json'), reverse=True)[:30]:
                    doc = read(path)
                    pending.append({key: doc.get(key) for key in ('day', 'state', 'failures', 'manifest_version')})
                return {'receipts': pending}
            if route.startswith('/api/logs/'):
                return {'log': log_tail(app, route.rsplit('/', 1)[-1])}

        if method == 'POST' and route.startswith('/api/system/exit/'):
            action = route.rsplit('/', 1)[-1]
            if action in {'prepare', 'continue', 'cancel'}:
                return app.exit(action, close=self.body().get('close', True) is True)

        with app.mutation:
            if app.intent().get('state') in {'prepared', 'waiting', 'stopping'}:
                if route != '/api/upstreams/probe':
                    raise Conflict('退出暂停期间不可更改配置或启动服务')
            version, config = store.current()
            if method == 'PUT' and route == '/api/config':
                data = self.body()
                new = store.publish(data['config'] | {'connections': config['connections']}, data['version'])
                app.guardian.tuning = store.current()[1]
                return {'version': new}
            if method == 'POST' and route == '/api/config/import':
                data = self.body()
                bundle = data['bundle']
                if bundle.get('schema') != 'guanheng.manager.config.v3':
                    raise ValueError('不支持该配置导出版本')
                imported = dict(bundle['data'], wt_credentials_file=config['wt_credentials_file'],
                                connections=config['connections'])
                new = store.publish(imported, data['version'])
                app.guardian.tuning = store.current()[1]
                return {'version': new}
            if method == 'POST' and route == '/api/upstreams/probe':
                return app.refresh_runtime()
            if method == 'POST' and route == '/api/system/autostart':
                from .desktop import autostart
                return autostart(app, self.body().get('enabled') is True)
            if method == 'POST' and route.startswith('/api/connections/'):
                parts = route.split('/')
                if len(parts) != 5:
                    raise ValueError('无效的连接操作')
                role, action = parts[-2:]
                if role not in ROLES:
                    raise ValueError('未知连接用途')
                if action == 'csr':
                    return {'csr': app.connections.csr(role, self.body().get('rotate') is True)}
                if action == 'activate':
                    return app.connections.activate(role, config, version, **self.body())
                if action == 'local':
                    return app.connections.import_local(role, config, version, **self.body())
            if method == 'POST' and route.startswith('/api/services/'):
                parts = route.split('/')
                if len(parts) != 5:
                    raise ValueError('无效的服务操作')
                name, action = parts[-2:]
                if action == 'start' and (name in SERVICES or name == 'all'):
                    if app.intent().get('state') == 'completed':
                        if name != 'web' and app.intent().get('web_drained'):
                            app.guardian.start('web')
                            raise Conflict('请等观衡 Web 核对并解除退出暂停后继续')
                    for service in SERVICES if name == 'all' else (name,):
                        app.guardian.start(service)
                    return {'requested': action}
                if action == 'stop' and name in {'observation', 'collection'}:
                    return {'stopped': app.guardian.stop(name)}
            if method == 'POST' and route == '/api/collection/retry':
                day = self.body()['day']
                if type(day) is not int or not 19900101 <= day <= 29991231:
                    raise ValueError('请输入交易日 YYYYMMDD')
                active = app.guardian.snapshot()['collection']
                if not active['pid']:
                    raise Conflict('请先启动采集服务')
                collected = read(store.config / str(active['config_version']) / 'collection.json')
                from .collection import locations
                work, job, _archive = locations(collected)
                if not (work / 'manifests' / f'{day}.json').is_file():
                    raise Conflict('该历史交易日未固化采集清单')
                request = job / 'archive-retry.json'
                if request.exists():
                    raise Conflict('已登记一个待执行的归档补跑')
                write(request, {'day': day})
                return {'requested': day}
            if method == 'POST' and route == '/api/observations/catalog':
                from .units import refresh_catalog
                refresh_catalog(store, config)
                return {'state': 'started'}
        raise ValueError('无此接口')
