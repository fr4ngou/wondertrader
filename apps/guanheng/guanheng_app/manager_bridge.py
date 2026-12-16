"""观衡与本机服务管理器之间的窄接口。浏览器凭据不参与服务认证。"""
from hashlib import sha256
from hmac import compare_digest
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException


def identity_digest(source, binding, route, epoch, ledger):
    raw = json.dumps([1, source, binding, route, epoch, ledger], ensure_ascii=False, separators=(',', ':'))
    return sha256(raw.encode()).hexdigest()


def _token(key):
    file = os.environ.get('GUANHENG_' + key + '_TOKEN_FILE')
    if file:
        try:
            token = Path(file).read_text(encoding='ascii').strip()
            if len(token) >= 32 and not any(c.isspace() for c in token):
                return 'Bearer ' + token
        except (OSError, UnicodeError):
            pass
    raise HTTPException(503, '管理器服务身份未配置或已失效')


def authorize_internal(request):
    if (not request.client or request.client.host != '127.0.0.1'
            or not request.scope.get('server')
            or request.headers.getlist('host') != [f"127.0.0.1:{request.scope['server'][1]}"]
            or any(k in request.headers for k in ('origin', 'referer', 'cookie', 'sec-fetch-site',
                                                   'sec-fetch-mode', 'sec-fetch-dest', 'sec-fetch-user'))
            or len(request.headers.getlist('authorization')) != 1
            or not compare_digest(request.headers['authorization'].encode(), _token('WEB').encode())):
        raise HTTPException(403, '需要本机管理器服务身份')


def preflight(payload, deadline):
    # 不跟随 HTTP 重定向，也不读取系统代理。令牌仅交给配置中的本机端口。
    url = urlsplit(os.environ.get('GUANHENG_MANAGER_URL', ''))
    if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port
            or url.netloc != f'127.0.0.1:{url.port}' or url.path not in ('', '/') or url.query or url.fragment):
        raise HTTPException(503, '尚未接入观衡管理器，无法核验策略目标')
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise HTTPException(504, '策略预检已超时')
    conn = HTTPConnection('127.0.0.1', url.port, timeout=min(remaining, 5))
    try:
        conn.request('POST', '/internal/strategy-preflight', json.dumps(payload).encode(),
                     {'Authorization': _token('MANAGER'), 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise HTTPException(409 if response.status in (403, 409, 422) else 503, '策略授权或目标校验未通过，请核对配置后重新预览')
        result = json.loads(response.read(65537))
        if not isinstance(result, dict) or monotonic() >= deadline:
            raise ValueError
        return result
    except (ValueError, OSError) as exc:
        raise HTTPException(503, '未能确认管理器预检结果') from exc
    finally:
        conn.close()
