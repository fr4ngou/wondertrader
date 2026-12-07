"""从原版 WtMonSvr 读取指定策略组，只公开运行状态和名称。"""
from http.cookiejar import CookieJar
import json
from math import isfinite
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SessionExpired(Exception):
    pass


class NativeWtMonitor:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        self.config = self.opener = self.auth = None
        self.lock = Lock()

    def _post(self, route, body, deadline):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError('WtMonSvr read deadline')
        req = Request(self.config['endpoint'].rstrip('/') + '/mgr/' + route,
                      data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        with self.opener.open(req, timeout=remaining) as response:
            value = json.load(response)
        if value['result'] == -999:
            raise SessionExpired()
        if value['result'] != 0:
            raise ValueError('WtMonSvr request failed')
        return value

    def _login(self, deadline):
        self.auth = None
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()), NoRedirect())
        login = self._post('login', {'loginid': self.config['loginid'], 'passwd': self.config['password']}, deadline)
        self.auth = {'token': login['token']} if login.get('token') else {}

    def _read_group(self, deadline, strategy_id):
        group_id = self.config['group_id']
        groups = self._post('qrygrp', self.auth, deadline)['groups']
        group = next((row for row in groups if row['id'] == group_id), None)
        if group is None or type(group['running']) is not bool:
            raise ValueError('WT strategy group is unavailable')
        selectors = dict(self.auth, groupid=group_id)
        strategies = self._post('qrystras', selectors, deadline)['strategies']
        channels = self._post('qrychnls', selectors, deadline)['channels']
        if not all(isinstance(values, list) and all(isinstance(value, str) for value in values)
                   for values in (strategies, channels)):
            raise ValueError('invalid WtMonSvr identifiers')
        running = group['running']
        if not running:
            watch = self._post('qrymon', selectors, deadline).get('config')
            if not isinstance(watch, dict) or not watch:
                running = None
        result = dict(state='available', group_id=group_id, running=running,
                      strategies=strategies, channels=channels)
        if strategy_id is not None:
            if strategy_id not in strategies:
                raise LookupError('WT strategy is not registered in the configured group')
            trades = self._post('qrytrds', dict(selectors, strategyid=strategy_id), deadline)['trades']
            if not isinstance(trades, list):
                raise ValueError('invalid WtMonSvr strategy trades')
            result['trades'] = [self._trade(row) for row in trades]
        return result

    @staticmethod
    def _trade(row):
        # 只透传原版策略成交公开字段。时间、方向/开平标签沿用 WT 文件。
        projected = {key: row[key] for key in ('code', 'time', 'direction', 'offset', 'price', 'volume', 'fee')}
        if (type(projected['time']) is not int or not 199001010000 <= projected['time'] <= 999912312359
                or any(not isinstance(projected[key], str) or not projected[key]
                       for key in ('code', 'direction', 'offset'))
                or any(type(projected[key]) not in (int, float) or not isfinite(projected[key])
                       for key in ('price', 'volume', 'fee'))):
            raise ValueError('invalid WtMonSvr strategy trade')
        return projected

    def read(self, deadline, strategy_id=None):
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError('WtMonSvr read deadline')
        try:
            config = json.loads(self.config_path.read_text(encoding='utf-8'))
            if config != self.config:
                uri = urlsplit(config['endpoint'])
                if (uri.scheme not in ('http', 'https') or uri.hostname not in ('127.0.0.1', '::1', 'localhost')
                        or uri.username or uri.password or uri.path not in ('', '/') or uri.query or uri.fragment):
                    raise ValueError('WtMonSvr endpoint must be a loopback origin')
                self.config, self.auth = config, None
            if self.auth is None:
                self._login(deadline)
            try:
                return self._read_group(deadline, strategy_id)
            except SessionExpired:
                self._login(deadline)
                return self._read_group(deadline, strategy_id)
        finally:
            self.lock.release()
