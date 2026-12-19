"""UI 同源校验与已认证观衡会话、独立本机模式的共同访问判断。"""

import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.responses import PlainTextResponse


_LOOPBACK_HOST = re.compile(rb'(?:127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?', re.IGNORECASE)


def is_local(request):
    return (request.client is not None
            and request.client.host in ('127.0.0.1', '::1')
            and request.url.hostname in ('localhost', '127.0.0.1', '::1'))


def ui_control_allowed(request, *, local_check=is_local):
    """受管入口使用登录会话，独立运行的应用保留原本机检查。"""
    valid = getattr(request.state, 'user_session_valid', None)
    return valid() if callable(valid) else local_check(request)


class LoopbackHostMiddleware:
    """观衡只监听回环地址，HTTP 请求也必须使用本机主机名。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            hosts = [value for key, value in scope['headers'] if key == b'host']
            host = _LOOPBACK_HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
            if host is None or (host[1] and not 1 <= int(host[1]) <= 65535):
                await PlainTextResponse('仅支持通过本机地址访问观衡', status_code=400)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def require_ui_origin(request, message):
    """沿既有回测同源规则；重复身份头和畸形Origin统一拒绝。"""
    for name in ("origin", "host", "sec-fetch-site"):
        if len(request.headers.getlist(name)) > 1:
            raise HTTPException(403, message)
    origin = request.headers.get("origin")
    if origin is not None:
        try:
            parsed = urlsplit(origin)
            allowed = (bool(origin) and not parsed.path and not parsed.query and not parsed.fragment
                       and not parsed.username and not parsed.password
                       and parsed.scheme == request.url.scheme
                       and parsed.netloc == request.headers.get("host"))
        except ValueError:
            allowed = False
        if not allowed:
            raise HTTPException(403, message)
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, message)
