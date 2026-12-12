"""从原版 WtMonSvr 读取指定策略组，只公开运行状态和名称。"""
from hashlib import sha256
from http.client import HTTPException
from http.cookiejar import CookieJar
from tempfile import NamedTemporaryFile
import json
import re
from math import isfinite
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SessionExpired(RuntimeError):
    pass


class StartNotSent(RuntimeError):
    pass


def registration_snapshot(group_id, values):
    payload = json.dumps(values, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return payload, sha256(group_id.encode() + b'/' + payload).hexdigest()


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
        try:
            with self.opener.open(req, timeout=remaining) as response:
                value = json.load(response)
        except HTTPException as exc:
            raise RuntimeError('WtMonSvr reply unavailable') from exc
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

    def _group(self, deadline):
        group_id = self.config['group_id']
        groups = self._post('qrygrp', self.auth, deadline)['groups']
        return next((row for row in groups if row['id'] == group_id), None)

    def _running(self, group, deadline):
        group_id = self.config['group_id']
        if group is None or type(group['running']) is not bool:
            raise ValueError('WT strategy group is unavailable')
        selectors = dict(self.auth, groupid=group_id)
        running = group['running']
        if not running:
            watch = self._post('qrymon', selectors, deadline).get('config')
            if not isinstance(watch, dict) or not watch:
                running = None
        return running

    def _read_group(self, deadline, strategy_id):
        group = self._group(deadline)
        group_id = self.config['group_id']
        if group is None:
            if strategy_id is not None:
                raise LookupError('WT group has not been registered')
            return dict(state='available', group_id=group_id, running=None, strategies=[], channels=[])
        running = self._running(group, deadline)
        selectors = dict(self.auth, groupid=group_id)
        strategies = self._post('qrystras', selectors, deadline)['strategies']
        channels = self._post('qrychnls', selectors, deadline)['channels']
        if not all(isinstance(values, list) and all(isinstance(value, str) for value in values)
                   for values in (strategies, channels)):
            raise ValueError('invalid WtMonSvr identifiers')
        result = dict(state='available', group_id=group_id, running=running,
                      strategies=strategies, channels=channels)
        if running and strategy_id is None and group.get('info') == 'guanheng.manifest.v1':
            watch = self._post('qrymon', selectors, deadline).get('config') or {}
            settings = self._registered_settings(group, watch)
            if settings is not None:
                result['run_settings'] = settings
        if strategy_id is not None:
            if strategy_id not in strategies:
                raise LookupError('WT strategy is not registered in the configured group')
            trades = self._post('qrytrds', dict(selectors, strategyid=strategy_id), deadline)['trades']
            if not isinstance(trades, list):
                raise ValueError('invalid WtMonSvr strategy trades')
            result['trades'] = [self._trade(row) for row in trades]
        return result

    @staticmethod
    def _registered_snapshot(group, watch):
        """Read the exact immutable snapshot named by the WatchDog registration."""
        match = re.fullmatch(r'(.+) --settings (\.guanheng-runs/([0-9a-f]{64})\.json)', watch.get('param', ''))
        if match is None or group.get('path') != watch.get('folder'):
            return None
        try:
            path = Path(watch['folder'])/match[2]
            if not path.resolve().is_relative_to(Path(watch['folder']).resolve()):
                return None
            payload = path.read_bytes()
            if sha256(group['id'].encode() + b'/' + payload).hexdigest() != match[3]:
                return None
            values = json.loads(payload)
            if values.get('entry') != match[1]:
                return None
            settings = {key: values[key] for key in ('strategy', 'entry', 'instruments', 'benchmarks', 'parameters')}
            return dict(settings=settings, digest=match[3], **{
                key: values[key] for key in ('run_id', 'strategy_version', 'config_version', 'parameters_digest')
                if key in values
            })
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    @classmethod
    def _registered_settings(cls, group, watch):
        snapshot = cls._registered_snapshot(group, watch)
        return snapshot['settings'] if snapshot else None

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
            self._connect(deadline)
            try:
                return self._read_group(deadline, strategy_id)
            except SessionExpired:
                self._login(deadline)
                return self._read_group(deadline, strategy_id)
        finally:
            self.lock.release()

    def _connect(self, deadline):
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        if config != self.config:
            uri = urlsplit(config['endpoint'])
            if (uri.scheme not in ('http', 'https') or uri.hostname not in ('127.0.0.1', '::1', 'localhost')
                    or uri.username or uri.password or uri.path not in ('', '/') or uri.query or uri.fragment):
                raise ValueError('WtMonSvr endpoint must be a loopback origin')
            self.config, self.auth = config, None
        if self.auth is None:
            self._login(deadline)

    def bound_group(self):
        try:
            return json.loads(self.config_path.read_bytes())['group_id']
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _registration(self, deadline):
        group = self._group(deadline)
        group_id = self.config['group_id']
        if group is None:
            # 原版 qrymon 对未登记组合返回 -1。还须排除同名独立调度。
            schedules = self._post('qrymons', self.auth, deadline)['schedules']
            if not isinstance(schedules, dict):
                raise ValueError('Invalid WatchDog schedule list')
            occupied = group_id in schedules
            return dict(group_id=group_id, registered=occupied, running=None if occupied else False)
        selectors = dict(self.auth, groupid=group_id)
        watch = self._post('qrymon', selectors, deadline).get('config') or {}
        snapshot = self._registered_snapshot(group, watch) if group.get('info') == 'guanheng.manifest.v1' else None
        running = group.get('running')
        return dict(group_id=group_id, registered=True,
                    running=running if type(running) is bool and (running or watch) else None,
                    snapshot=snapshot, pid=group.get('pid') or watch.get('pid'))

    def registration(self, deadline):
        if not self.lock.acquire(timeout=max(0, deadline-monotonic())):
            raise TimeoutError('WtMonSvr registration deadline')
        try:
            self._connect(deadline)
            try:
                return self._registration(deadline)
            except SessionExpired:
                self._login(deadline)
                return self._registration(deadline)
        finally:
            self.lock.release()

    def start_selected(self, deadline, expected_group, manifest, values, python):
        """在启停锁内完成绑定检查、快照持久化、登记与启动。"""
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise StartNotSent('等待 WatchDog 启停锁超时')
        dispatching = False
        try:
            self._connect(deadline)
            if self.config.get('allow_group_control') is not True or expected_group != self.config['group_id']:
                raise PermissionError()
            folder = str(manifest.folder.resolve())
            entry = manifest.entry.as_posix()
            # WatchDog 使用空格切分 param；目录和解释器由独立字段传送。
            if any(ch.isspace() for ch in entry) or "'" in entry:
                raise ValueError('在线入口的相对文件名不能包含空格')
            owner = 'guanheng.manifest.v1'
            payload, digest = registration_snapshot(expected_group, values)
            relative = '.guanheng-runs/' + digest + '.json'
            argument = entry + ' --settings ' + relative
            name = manifest.data['name']
            if any("'" in s for s in (expected_group, folder, python, argument, name)):
                raise ValueError('上游 WatchDog 不支持登记字段包含单引号')
            groups = self._post('qrygrp', self.auth, deadline)['groups']
            group = next((g for g in groups if g['id'] == expected_group), None)
            watches = self._post('qrymons', self.auth, deadline)['schedules']
            watch = watches.get(expected_group)
            if (group and group.get('info') != owner) or (watch and not group):
                raise LookupError('组名已用于其他 WatchDog 登记')
            same = bool(watch and group and group['path'] == folder and watch.get('folder') == folder
                        and watch.get('path') == python and watch.get('param') == argument)
            if group and type(group.get('running')) is not bool:
                raise LookupError('WatchDog 当前进程状态无法核实')
            if group and group['running']:
                if values.get('run_id'):
                    raise LookupError('WatchDog 策略组已有运行，请核对当前运行')
                if not same:
                    raise LookupError('请先停止当前策略组再更改策略或参数')
                return dict(group_id=expected_group, requested_running=True)
            target = manifest.folder/relative
            target.parent.mkdir(exist_ok=True)
            with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                tmp.write(payload)
            Path(tmp.name).replace(target)
            if not group or group['path'] != folder or group.get('name') != name:
                self._post('addgrp', dict(self.auth, groupid=expected_group, name=name, path=folder,
                           info=owner, gtype=manifest.data['engine'], env='product',
                           action='mod' if group else 'add'), deadline)
            if not same:
                schedule = dict(active=False, weekflag='0000000', tasks=[dict(active=False) for _ in range(6)])
                config = dict(id=expected_group, path=python, folder=folder, param=argument, group=True,
                              span=1, guard=False, redirect=False, schedule=schedule, mqurl='')
                self._post('cfgmon', dict(self.auth, config=config), deadline)
            registered = self._post('qrymon', dict(self.auth, groupid=expected_group), deadline).get('config') or {}
            if (registered.get('path'), registered.get('folder'), registered.get('param')) != (python, folder, argument):
                raise LookupError('WatchDog 登记与本次请求不一致')
            dispatching = True
            self._post('startgrp', dict(self.auth, groupid=expected_group), deadline)
            return dict(group_id=expected_group, requested_running=True)
        except SessionExpired as exc:
            self.auth = None
            raise StartNotSent('WatchDog 登录已过期') from exc
        except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError) as exc:
            if dispatching:
                raise
            raise StartNotSent('WatchDog 登记未完成，未发出启动请求') from exc
        finally:
            self.lock.release()

    def control_enabled(self):
        try:
            return json.loads(self.config_path.read_bytes()).get('allow_group_control') is True
        except (OSError, ValueError, AttributeError):
            return False

    def control(self, deadline, expected_group, action, *, expected_run=None):
        """串行校验当前绑定。只有读状态时可重试，启停请求只发送一次。"""
        if not self.lock.acquire(timeout=max(0, deadline-monotonic())):
            raise TimeoutError()
        try:
            self._connect(deadline)
            if self.config.get('allow_group_control') is not True or expected_group != self.config['group_id']:
                raise PermissionError()
            def current():
                if expected_run is None:
                    return self._running(self._group(deadline), deadline)
                registration = self._registration(deadline)
                if (registration.get('snapshot') or {}).get('run_id') != expected_run:
                    raise LookupError('WatchDog 当前登记已切换到其他运行')
                return registration.get('running')

            try:
                before = current()
            except SessionExpired:
                self._login(deadline)
                before = current()
            if before is None:
                raise LookupError()
            want = action == 'start'
            if before != want:
                try:
                    self._post('startgrp' if want else 'stopgrp', dict(self.auth, groupid=expected_group), deadline)
                except SessionExpired as exc:
                    self.auth = None
                    raise RuntimeError('session expired') from exc
            return dict(group_id=expected_group, requested_running=want)
        finally:
            self.lock.release()
