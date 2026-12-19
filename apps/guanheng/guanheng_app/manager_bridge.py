"""观衡与本机服务管理器之间的窄接口。浏览器凭据不参与服务认证。"""
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path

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
