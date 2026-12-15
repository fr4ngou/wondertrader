"""Guanheng Server 在同一 ASGI 应用内提供业务和受保护的系统管理。"""

import os
import signal
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .configuration import apply, document, initialize_settings
from .connections import RuntimeUnavailable
from .guardian import RequestError
from .http import ASSETS, SESSION_HEADER, STATIC, Tickets, admin_action, diagnostics
from .preflight import Conflict
from .service import EXIT_PENDING, Manager
from .state import ROOT, Store, lease, private_root

HEADERS = {
    'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
                               "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
}


def control(app, method, route, data):
    if route in ('/api/system/autostart', '/api/system/exit-notice'):
        raise HTTPException(404)
    if route == '/api/diagnostics' and method == 'GET':
        return Response(diagnostics(app), media_type='application/zip', headers=HEADERS)
    if method == 'GET' and route in ('/api/config', '/api/config/export'):
        version, config = app.store.current()
        values = document(config)
        if route.endswith('export'):
            return values
        return dict(config=values, version=version, running_version=app.server_version,
                    web_restart_required=app.web_restart_required(version, config))
    if (method, route) in {('PUT', '/api/config'), ('POST', '/api/config/import')}:
        with app.mutation:
            if app.intent().get('state') in EXIT_PENDING | {'resuming'}:
                raise Conflict('请先完成停机核对')
            values = data['config' if method == 'PUT' else 'bundle']
            if not isinstance(values, dict) or 'server_port' in values and values['server_port'] != app.port:
                raise ValueError('请在观衡启动器修改服务端口')
            version = apply(app.store, values, data['version'])
            _, config = app.store.current()
            app.guardian.tuning = config
            return dict(version=version, web_restart_required=app.web_restart_required(version, config))
    return admin_action(app, method, route, lambda: data)


def admin_router(app):
    from guanheng_app.manager_bridge import authorize_internal

    router = APIRouter(include_in_schema=False)
    tickets = Tickets()
    host = f'127.0.0.1:{app.port}'

    @router.get('/internal/server-ready')
    def ready():
        return dict(version=app.server_version, pid=os.getpid(), launcher=os.getppid())

    @router.post('/internal/launcher/ticket')
    def issue(request: Request):
        authorize_internal(request)
        return JSONResponse({'ticket': tickets.mint()}, headers=HEADERS)

    @router.api_route('/admin/{path:path}', methods=['GET', 'POST', 'PUT', 'DELETE'])
    async def manage(path: str, request: Request):
        headers, method, route = request.headers, request.method, '/' + path
        origin = headers.getlist('origin')
        # 从另一个环回端口打开管理首页属于 same-site 导航。只放行静态页面，接口仍要求同源。
        public_asset = method == 'GET' and route in STATIC
        if (not request.client or request.client.host != '127.0.0.1' or headers.getlist('host') != [host]
                or (origin and origin != ['http://' + host]) or (method != 'GET' and not origin)
                or (not public_asset and headers.get('sec-fetch-site') in ('same-site', 'cross-site'))
                or request.url.query):
            raise HTTPException(403, '仅限本机同源访问')
        if method == 'GET' and route in STATIC:
            filename, mime = STATIC[route]
            return Response((ASSETS / filename).read_bytes(), media_type=mime, headers=HEADERS)
        exchange = method == 'POST' and route == '/api/system/ticket'
        sessions = headers.getlist(SESSION_HEADER)
        if not exchange and (len(sessions) != 1 or not tickets.allowed(sessions[0])):
            raise HTTPException(403, '请从观衡启动器重新打开系统管理')
        try:
            data = {}
            if method != 'GET':
                if ('transfer-encoding' in headers or not 0 < int(headers.get('content-length', '0')) <= 131072
                        or headers.get('content-type', '').split(';')[0] != 'application/json'):
                    raise ValueError('需要不超过 128 KiB 的 JSON')
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError('需要 JSON 对象')
            if exchange:
                return JSONResponse({'session': tickets.exchange(data.get('ticket'))}, headers=HEADERS)
            result = await run_in_threadpool(control, app, method, route, data)
            return result if isinstance(result, Response) else JSONResponse(result, headers=HEADERS)
        except PermissionError:
            raise HTTPException(403, '本机授权无效，请从启动器重新进入') from None
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from None
        except (RequestError, RuntimeUnavailable, OSError, RuntimeError, ImportError):
            raise HTTPException(503, '本机服务不可用，请检查日志') from None

    return router


def application(app):
    from guanheng_app.app import create_app
    from guanheng_app.settings import ConsoleSettings
    from guanheng_app.strategy_control import WEB_RESTART_REQUIRED

    version, config = app.store.current()
    folder = app.store.config / str(version)
    app.port = config['web_port']
    app.loaded_web_configuration = app.web_configuration(version, config)
    os.environ.update(app.web_env(version))

    def preflight(payload, deadline):
        with app.mutation:
            if monotonic() >= deadline or app.intent().get('state') in EXIT_PENDING | {'resuming', 'completed'}:
                raise HTTPException(409, '预检超时或正在停机')
            try:
                current = app.strategy_config_version()
                if current is None:
                    raise HTTPException(409, WEB_RESTART_REQUIRED)
                if current != payload.get('config_version'):
                    raise Conflict('受管配置已变化，请重新预览')
                return app.preflight.submit(payload)
            except Conflict as exc:
                raise HTTPException(409, str(exc)) from None
            except (OSError, ValueError, KeyError, RuntimeError, TypeError):
                raise HTTPException(409, '策略授权或目标核对失败，请重新预览') from None

    return create_app(settings=ConsoleSettings.load(str(folder / 'guanheng.local.json')),
                      static_directory=config['static_directory'], management=admin_router(app),
                      strategy_preflight=preflight, deployment_status=app.deployment_status,
                      strategy_config_version=app.strategy_config_version)


def run(root, mock):
    import uvicorn
    from guanheng_app.__main__ import HTTP_LOOP
    if mock and root == (ROOT / 'build/guanheng-manager').resolve():
        raise ValueError('mock 须使用独立的 --root')
    private = private_root(root, mock)
    with lease(private / 'server.lock') as hold:
        if hold is None:
            raise RuntimeError('此部署的 Guanheng Server 已在运行')
        store = Store(root)
        version = initialize_settings(store)
        app = Manager(store, private, mock, server_version=version)
        api = application(app)
        class GuanhengServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                if self.started:
                    app.start()

        server = GuanhengServer(uvicorn.Config(api, host='127.0.0.1', port=app.port,
                                              loop=HTTP_LOOP, access_log=False, proxy_headers=False))
        if os.name == 'nt':
            signal.signal(signal.SIGBREAK, lambda *_: setattr(server, 'should_exit', True))
        try:
            server.run()
        finally:
            if app.guardian.thread.ident is not None:
                app.close()
    return 0
