"""受管观衡的单操作者凭据、可撤销会话与 HTTP 准入。"""

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import json
import logging
import re
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from .state import read, write

COOKIE = 'guanheng_user'
CHALLENGE = 'guanheng_login'
CSRF = 'x-guanheng-csrf'
IDLE = 30 * 60
LIFETIME = 12 * 3600
SAFE = {'GET', 'HEAD'}
PAGE_NAMES = {'dashboard', 'market', 'account', 'orders', 'strategies', 'management', 'operations',
         'portfolio', 'backtests', 'observation', 'research', 'news', 'grafana', 'audit'}
PAGE_PATHS = {'/'} | {'/' + name + suffix for name in PAGE_NAMES for suffix in ('', '/')}
AUTH_ROUTES = {('GET', '/v1/auth/setup'), ('GET', '/v1/auth/challenge'), ('POST', '/v1/auth/login')}
LOG = logging.getLogger('uvicorn.error')


def password_hash(password):
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    from secrets import token_bytes

    if not isinstance(password, str) or not 15 <= len(password) <= 256:
        raise ValueError('观衡密码须为 15 至 256 个字符')
    return Argon2id(salt=token_bytes(16), length=32, iterations=2, lanes=1,
                    memory_cost=19456).derive_phc_encoded(password.encode())


def set_account(path, username, password):
    if not re.fullmatch(r'[A-Za-z0-9_.@-]{1,64}', username):
        raise ValueError('观衡用户名须为 1 至 64 个字母、数字或 . _ @ -')
    write(path, {'username': username, 'password_hash': password_hash(password)}, private=True)


def matches_password(password, digest):
    from cryptography.exceptions import InvalidKey
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

    try:
        Argon2id.verify_phc_encoded(password.encode(), digest)
        return True
    except (InvalidKey, UnicodeError):
        return False


def same(left, right):
    return isinstance(left, str) and compare_digest(left.encode(), right.encode())


def key(token):
    return sha256(token.encode()).hexdigest()


@dataclass
class Session:
    username: str
    csrf: str
    origin: str
    started: float
    used: float


class UserAuth:
    def __init__(self, account, origin):
        self.account = account
        self.origin = origin
        self.sessions = {}
        self.pending = {}
        # 每个受信入口共享其限额，本机登录保留独立限额。
        self.attempts = {}
        self.lock = Lock()

    def available(self):
        return self.account.is_file()

    def challenge(self, *, origin=None):
        origin = origin or self.origin
        with self.lock:
            now = monotonic()
            pending = {k: v for k, v in self.pending.get(origin, {}).items() if v[1] > now}
            if len(pending) >= 256:
                pending.pop(next(iter(pending)))
            token, proof = token_urlsafe(32), token_urlsafe(32)
            pending[key(token)] = proof, now + 300
            self.pending[origin] = pending
            return token, proof

    def limit_password_check(self, now, origin):
        attempts = self.attempts.setdefault(origin, deque())
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 8:
            raise HTTPException(429, '密码验证尝试过多，请稍后重试')
        attempts.append(now)

    def login(self, browser, proof, username, password, previous, *, origin=None):
        origin = origin or self.origin
        with self.lock:
            now = monotonic()
            pending = self.pending.get(origin, {}).pop(key(browser), None)
            if not pending or pending[1] <= now or not same(proof, pending[0]):
                raise HTTPException(403, '登录验证已失效，请重试')
            if not self.available():
                raise HTTPException(503, '请先在服务器本机设置观衡登录凭据')
            self.limit_password_check(now, origin)
            account = read(self.account)
            valid = matches_password(password, account['password_hash'])
            if not valid or not same(username, account['username']):
                LOG.warning('观衡登录失败')
                raise HTTPException(401, '用户名或密码错误')
            self.sessions = {k: s for k, s in self.sessions.items() if self.alive(s, now)}
            previous_id = key(previous)
            previous_session = self.sessions.get(previous_id)
            if previous_session and previous_session.origin == origin:
                del self.sessions[previous_id]
            if len(self.sessions) >= 128:
                self.sessions.pop(next(iter(self.sessions)))
            token = token_urlsafe(32)
            session = self.sessions[key(token)] = Session(account['username'], token_urlsafe(32), origin, now, now)
            LOG.info('观衡登录成功 %s', session.username)
            return token, session

    @staticmethod
    def alive(session, now):
        return now < min(session.used + IDLE, session.started + LIFETIME)

    def get(self, session_id, *, origin=None, touch=False):
        with self.lock:
            session = self.sessions.get(session_id)
            now = monotonic()
            if session is None or not self.alive(session, now):
                self.sessions.pop(session_id, None)
                return None
            if session.origin != (origin or self.origin):
                return None
            if touch:
                session.used = now
            return session

    def logout(self, session_id, *, origin=None, all_devices=False):
        with self.lock:
            current = self.sessions.get(session_id)
            valid = current and current.origin == (origin or self.origin) and self.alive(current, monotonic())
            if all_devices:
                if not valid:
                    raise HTTPException(401, '会话已失效')
                self.sessions.clear()
            elif valid:
                del self.sessions[session_id]

    def change_password(self, session_id, old, new, *, origin=None):
        with self.lock:
            session = self.sessions.get(session_id)
            now = monotonic()
            if not session or session.origin != (origin or self.origin) or not self.alive(session, now):
                raise HTTPException(401, '会话已失效')
            self.limit_password_check(now, session.origin)
            if not matches_password(old, read(self.account)['password_hash']):
                raise HTTPException(403, '当前密码错误')
            try:
                set_account(self.account, session.username, new)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            self.sessions.clear()
            LOG.info('观衡密码已修改 %s', session.username)


def public_asset(scope):
    path = scope['path']
    return scope['method'] in SAFE and (path.startswith('/assets/') or path in PAGE_PATHS or path == '/admin/')


class UserAccessMiddleware:
    def __init__(self, app, auth, internal_port, public_origin='', public_port=None):
        self.app, self.auth, self.internal_port = app, auth, internal_port
        self.public_origin, self.public_port = public_origin, public_port

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path, method = scope['path'], scope['method']
        section = path[1:].partition('/')[0]
        internal_path = section == 'internal'
        internal_listener = (self.internal_port is not None
                             and scope.get('server') == ('127.0.0.1', self.internal_port))
        if internal_path or internal_listener:
            if internal_path and internal_listener:
                await self.app(scope, receive, send)
            else:
                await JSONResponse({'detail': '接口不存在'}, status_code=404)(scope, receive, send)
            return

        async def no_store(message):
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers['Cache-Control'] = 'no-store'
                headers['X-Content-Type-Options'] = 'nosniff'
                headers['Referrer-Policy'] = 'no-referrer'
                headers['Content-Security-Policy'] = "frame-ancestors 'none'; base-uri 'self'; frame-src 'none'; object-src 'none'; form-action 'self'"
            await send(message)

        async def reject(status, detail):
            await JSONResponse({'detail': detail}, status_code=status)(scope, receive, no_store)

        public = self.public_port is not None and scope.get('server') == ('127.0.0.1', self.public_port)
        origin = self.public_origin if public else self.auth.origin
        request = Request(scope)
        if request.headers.getlist('host') != [origin.split('://', 1)[1]]:
            await reject(400, '请使用观衡配置的访问地址')
            return
        if public:
            if section == 'admin' or (section == 'management' and path not in {'/management', '/management/'}):
                await reject(404, '接口不存在')
                return
            # 外部 TLS 在 A 终止。只按接入的本机监听端口确认协议。
            scope = dict(scope, scheme='https')
        scope.setdefault('state', {}).update(user_origin=origin, user_management_available=not public)
        if method not in SAFE and (request.headers.getlist('origin') != [origin]
                                   or request.headers.get('sec-fetch-site') not in (None, 'same-origin')):
            await reject(403, '观衡仅接受同源写请求')
            return
        if not (public_asset(scope) or (method, path) in AUTH_ROUTES):
            session_id = key(request.cookies.get(COOKIE, ''))
            session = await run_in_threadpool(self.auth.get, session_id, origin=origin)
            if session is None:
                await reject(401, '请登录观衡')
                return
            proofs = request.headers.getlist(CSRF)
            if method not in SAFE and (len(proofs) != 1 or not same(proofs[0], session.csrf)):
                await reject(403, '请求验证已失效，请刷新页面')
                return
            scope['state'].update(user_session_id=session_id,
                                  user_session_valid=lambda: self.auth.get(session_id, origin=origin) is not None)
        await self.app(scope, receive, no_store)


async def auth_body(request):
    if request.headers.get('content-type', '').split(';')[0] != 'application/json':
        raise HTTPException(415, '需要 JSON 对象')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            raise HTTPException(413, '登录请求过大')
        data.extend(chunk)
    try:
        result = json.loads(data)
        if not isinstance(result, dict) or any(not isinstance(v, str) or len(v) > 256 for v in result.values()):
            raise ValueError
        return result
    except (ValueError, UnicodeError):
        raise HTTPException(400, '登录请求格式无效') from None


def auth_routes(auth):
    router = APIRouter(prefix='/v1/auth', include_in_schema=False)

    def cookie_flags(request):
        return {'httponly': True, 'secure': request.state.user_origin.startswith('https://'), 'samesite': 'strict'}

    @router.get('/setup')
    def setup_status():
        return {'configured': auth.available()}

    @router.get('/challenge')
    def challenge(request: Request):
        token, proof = auth.challenge(origin=request.state.user_origin)
        response = JSONResponse({'csrf': proof, 'configured': auth.available()})
        response.set_cookie(CHALLENGE, token, path='/v1/auth', max_age=300, **cookie_flags(request))
        return response

    def session_details(request, session):
        remaining = max(0, min(session.used + IDLE, session.started + LIFETIME) - monotonic())
        return {'username': session.username, 'csrf': session.csrf, 'expires_at': int(time() + remaining),
                'expires_in_seconds': remaining, 'management_available': request.state.user_management_available}

    @router.post('/login')
    async def login(request: Request):
        body = await auth_body(request)
        proofs = request.headers.getlist(CSRF)
        if len(proofs) != 1:
            raise HTTPException(403, '登录验证已失效，请重试')
        token, session = await run_in_threadpool(auth.login, request.cookies.get(CHALLENGE, ''), proofs[0],
                                                  body.get('username', ''), body.get('password', ''),
                                                  request.cookies.get(COOKIE, ''), origin=request.state.user_origin)
        response = JSONResponse(session_details(request, session))
        cookie = cookie_flags(request)
        response.delete_cookie(CHALLENGE, path='/v1/auth', **cookie)
        response.set_cookie(COOKIE, token, path='/', max_age=LIFETIME, **cookie)
        return response

    def current(request, touch=False):
        session = auth.get(request.state.user_session_id, origin=request.state.user_origin, touch=touch)
        if session is None:
            raise HTTPException(401, '会话已失效')
        return session_details(request, session)

    @router.get('/session')
    def session(request: Request):
        return current(request)

    @router.post('/activity')
    def activity(request: Request):
        return current(request, touch=True)

    def signed_out(request):
        response = JSONResponse({'signed_out': True})
        response.delete_cookie(COOKIE, path='/', **cookie_flags(request))
        return response

    @router.post('/logout')
    def logout(request: Request):
        auth.logout(request.state.user_session_id, origin=request.state.user_origin)
        LOG.info('观衡当前会话已退出')
        return signed_out(request)

    @router.post('/logout-all')
    def logout_all(request: Request):
        auth.logout(request.state.user_session_id, origin=request.state.user_origin, all_devices=True)
        LOG.info('观衡全部会话已退出')
        return signed_out(request)

    @router.post('/password')
    async def password(request: Request):
        body = await auth_body(request)
        await run_in_threadpool(auth.change_password, request.state.user_session_id,
                                body.get('current_password', ''), body.get('new_password', ''),
                                origin=request.state.user_origin)
        return signed_out(request)

    return router
