"""从原版 WtMonSvr 读取指定策略组，只公开运行状态和名称。"""
from hashlib import sha256
from http.client import HTTPException
from http.cookiejar import CookieJar
from tempfile import NamedTemporaryFile
import json
import os
import re
from math import isfinite
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request, build_opener

from .job_publication import atomic, read


OWNER = 'guanheng.manifest.v1'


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
    def __init__(self, config_path, *, selected_group=None):
        self.selected_group = selected_group
        self.config_path = Path(config_path)
        self.config = self.opener = self.auth = None
        self.lock = Lock()
        self.results_path = None
        self.results_after = 0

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
        products = login.get('userinfo', {}).get('products', self.config['group_id'])
        self.products = set(products.split(',')) if isinstance(products, str) and products else set(products)
        self.auth = {'token': login['token']} if login.get('token') else {}

    def _group_rows(self, deadline):
        return self._post('qrygrp', self.auth, deadline)['groups']

    def _group(self, deadline):
        group_id = self.config['group_id']
        return next((row for row in self._group_rows(deadline) if row['id'] == group_id), None)

    def _visible_groups(self, deadline):
        return {row['id']: row for row in self._group_rows(deadline)
                if isinstance(row.get('id'), str) and re.fullmatch(r'[\w.+@ -]{1,128}', row['id'])
                and row['id'] not in ('.', '..', 'all')
                and (not self.products or row['id'] in self.products)}

    def _portfolio_status(self, groups, primary, deadline):
        schedules = {}
        if any(row.get('running') is False and identifier != primary['group_id']
               for identifier, row in groups.items()):
            try:
                schedules = self._schedules(deadline)
            except SessionExpired:
                raise
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                pass  # 只有组合存在的证据时，停止状态保持未知。
        rows = []
        for identifier, group in groups.items():
            name = group.get('name')
            running = group.get('running')
            actual = primary['running'] if identifier == primary['group_id'] else (
                True if running is True else False if running is False and schedules.get(identifier) else None)
            rows.append(dict(id=identifier, name=name if isinstance(name, str) and name.strip() and len(name) <= 128
                             else identifier, running=actual))
        return rows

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

    def _read_group(self, deadline, strategy_id, groups=None):
        group_id = self.config['group_id']
        group = self._group(deadline) if groups is None else groups.get(group_id)
        if group is None:
            if strategy_id is not None:
                raise LookupError('WT group has not been registered')
            return dict(state='available', group_id=group_id, running=None, strategies=[], channels=[])
        running = self._running(group, deadline)
        selectors = dict(self.auth, groupid=group_id)
        if group.get('info') == OWNER:
            watch = self._post('qrymon', selectors, deadline).get('config') or {}
            if self._pending_registration(group, watch):
                if strategy_id is not None:
                    raise LookupError('WT 调度登记尚未完成')
                return dict(state='available', group_id=group_id, running=False,
                            strategies=[], channels=[], results_pending=True)
            snapshot = self._registered_snapshot(group, watch)
            if not snapshot:
                raise ValueError('WT 策略目录与启动登记不一致')
            if group['path'] != watch['folder']:
                # wtpy 0.9.9.3 DataMgr retains marker and CSV paths by group id for
                # 60 seconds, even after addgrp(mod). Do not consult that cache
                # after a path change or when a restarted Web cannot know its age.
                self._track_results(group_id, group['path'])
                if monotonic() < self.results_after:
                    if strategy_id is not None:
                        raise RuntimeError('等待 WT 监控切换恢复目录')
                    return dict(state='available', group_id=group_id, running=running,
                                strategies=[], channels=[], run_settings=snapshot['settings'],
                                results_pending=True)
        strategies = self._post('qrystras', selectors, deadline)['strategies']
        channels = self._post('qrychnls', selectors, deadline)['channels']
        if not all(isinstance(values, list) and all(isinstance(value, str) for value in values)
                   for values in (strategies, channels)):
            raise ValueError('invalid WtMonSvr identifiers')
        result = dict(state='available', group_id=group_id, running=running,
                      strategies=strategies, channels=channels)
        if running and strategy_id is None and group.get('info') == OWNER:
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

    def _track_results(self, group_id, path, *, changed=False):
        key = (group_id, path)
        if changed or key != self.results_path:
            self.results_path = key
            self.results_after = monotonic() + 61

    @staticmethod
    def _registered_snapshot(group, watch):
        """Read the exact immutable snapshot named by the WatchDog registration."""
        match = re.fullmatch(r'(.+) --settings (\.guanheng-runs/([0-9a-f]{64})\.json)', watch.get('param', ''))
        if match is None:
            return None
        try:
            path = Path(watch['folder'])/match[2]
            if not path.resolve().is_relative_to(Path(watch['folder']).resolve()):
                return None
            payload = path.read_bytes()
            if sha256(group['id'].encode() + b'/' + payload).hexdigest() != match[3]:
                return None
            values = json.loads(payload)
            expected_entry = values.get('entry')
            host_script = (Path(__file__).resolve().parents[3] / 'strategies/host/launch.py').resolve().as_posix()
            host_entries = (
                f"{host_script} run {values.get('strategy')}",
                f"-m strategies.host run {values.get('strategy')}",
            )
            if (match[1] not in (expected_entry, *host_entries)
                    or group.get('path') != values.get('runtime_dir', watch['folder'])):
                return None
            settings = {key: values[key] for key in ('strategy', 'entry', 'instruments', 'benchmarks', 'parameters')}
            if values.get('portfolio_id'):
                settings.update({key: values[key] for key in ('portfolio_id', 'group_revision') if key in values})
                settings['members'] = [
                    {key: member[key] for key in ('instance_name', 'strategy', 'strategy_version',
                                                   'instruments', 'benchmarks', 'parameters') if key in member}
                    for member in values.get('members', [])
                ]
            # 过滤标的以实际启动快照为准，不能使用停机后编辑的组定义。
            member_codes = [code for member in values.get('members', []) for code in member['instruments']]
            return dict(settings=settings, digest=match[3], **({'member_codes': member_codes} if member_codes else {}), **{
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

    def read(self, deadline, strategy_id=None, *, include_portfolios=False):
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError('WtMonSvr read deadline')

        def observe():
            if not include_portfolios:
                return self._read_group(deadline, strategy_id)
            groups = self._visible_groups(deadline)
            result = self._read_group(deadline, strategy_id, groups)
            result['portfolios'] = self._portfolio_status(groups, result, deadline)
            return result

        try:
            self._connect(deadline)
            try:
                return observe()
            except SessionExpired:
                self._login(deadline)
                return observe()
        finally:
            self.lock.release()

    def _connect(self, deadline):
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        if self.selected_group:
            config['group_id'] = self.selected_group
        if config != self.config:
            uri = urlsplit(config['endpoint'])
            if (uri.scheme not in ('http', 'https') or uri.hostname not in ('127.0.0.1', '::1', 'localhost')
                    or uri.username or uri.password or uri.path not in ('', '/') or uri.query or uri.fragment):
                raise ValueError('WtMonSvr endpoint must be a loopback origin')
            self.config, self.auth = config, None
        if self.auth is None:
            self._login(deadline)
        if self.selected_group and self.products and self.selected_group not in self.products:
            self.auth = None
            raise PermissionError('组合不在 WT 监控授权范围')

    def group_ids(self, deadline):
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError()
        try:
            self._connect(deadline)
            return sorted(self.products)
        finally:
            self.lock.release()

    def remove_owned(self, deadline, expected_run):
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError()
        try:
            self._connect(deadline)
            state = self._registration(deadline)
            if not state['registered']:
                return
            group = self.config['group_id']
            watch = self._schedules(deadline).get(group, {})
            if (not self.control_enabled() or state['running'] is not False or not expected_run
                    or (state.get('snapshot') or {}).get('run_id') != expected_run
                    or watch.get('running') or watch.get('guard') or (watch.get('schedule') or {}).get('active')):
                raise ValueError('无法核实原生登记归属')
            self._post('delgrp', dict(self.auth, groupid=group), deadline)
            if self._registration(deadline)['registered']:
                raise ValueError('未确认原生登记已删除')
        finally:
            self.lock.release()

    def bound_group(self):
        try:
            return self.selected_group or json.loads(self.config_path.read_bytes())['group_id']
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _receipt(self, group_path):
        scope = [self.config['endpoint'], self.config['group_id']]
        key = sha256(json.dumps(scope).encode()).hexdigest()
        path = Path(group_path)/('.guanheng-register-' + key + '.json')
        # 组合 UID、恢复标识和登记摘要叠加后可能超过 MAX_PATH。
        # 扩展路径只用于本地文件操作，不修改 WatchDog 登记的原始路径。
        if (os.name == 'nt' and path.is_absolute() and '..' not in path.parts
                and not str(path).startswith(('\\\\?\\', '\\\\.\\'))):
            if path.drive.startswith('\\\\'):
                return Path('\\\\?\\UNC\\' + str(path)[2:])
            return Path('\\\\?\\' + str(path))
        return path

    @staticmethod
    def _binding(watch):
        if not watch:
            return None
        binding = {k: watch.get(k) for k in ('id', 'path', 'folder', 'param', 'guard', 'redirect')}
        # WatchDog 重启后会重建 schedule.active，实际定时任务和星期掩码必须保持一致。
        schedule = watch.get('schedule') or {}
        binding['schedule'] = {k: schedule.get(k) for k in ('weekflag', 'tasks')}
        return binding

    def _pending_registration(self, group, watch):
        # addgrp 和 cfgmon 是独立写入。只承认派发前留下的本地凭据，
        # 不能仅凭同名、running=False 或一个通用 info 标记接管调度。
        if (group.get('info') != OWNER or group.get('running') is not False
                or group.get('pid') or watch.get('pid') or watch.get('running')
                or not group.get('path')):
            return None
        path = self._receipt(group['path'])
        if not path.is_absolute() or not path.exists() or path.resolve() != path:
            return None
        receipt = read(path)
        if (not receipt or receipt.get('group_id') != group['id'] or receipt.get('name') != group.get('name')
                or receipt.get('path') != group['path'] or receipt.get('endpoint') != self.config['endpoint']
                or self._binding(watch) not in (receipt['before'], receipt['after'])):
            return None
        snapshot = self._registered_snapshot(group, receipt['after'])
        if snapshot and snapshot.get('run_id') and snapshot['digest'] == receipt['digest']:
            return snapshot
        return None

    def _schedules(self, deadline):
        schedules = self._post('qrymons', self.auth, deadline)['schedules']
        if not isinstance(schedules, dict):
            raise ValueError('Invalid WatchDog schedule list')
        return schedules

    def _registration(self, deadline):
        group = self._group(deadline)
        group_id = self.config['group_id']
        if group is None:
            # 原版 qrymon 对未登记组合返回 -1。还须排除同名独立调度。
            occupied = group_id in self._schedules(deadline)
            return dict(group_id=group_id, registered=occupied, running=None if occupied else False)
        selectors = dict(self.auth, groupid=group_id)
        watch = self._post('qrymon', selectors, deadline).get('config') or {}
        pending = self._pending_registration(group, watch)
        if pending:
            listed = self._schedules(deadline).get(group_id, {})
            if (listed.get('running') or listed.get('pid') or self._binding(listed) != self._binding(watch)):
                raise ValueError('WatchDog 调度状态不一致')
            return dict(group_id=group_id, registered=True, running=False, snapshot=pending, not_dispatched=True)
        snapshot = self._registered_snapshot(group, watch) if group.get('info') == OWNER else None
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
            # DataMgr reads <group.path>/generated. WatchDog runs entry relative to folder.
            group_path = values.get('runtime_dir', folder)
            entry = manifest.entry.as_posix()
            # WatchDog 使用空格切分 param；目录和解释器由独立字段传送。
            if any(ch.isspace() for ch in entry) or "'" in entry:
                raise ValueError('在线入口的相对文件名不能包含空格')
            payload, digest = registration_snapshot(expected_group, values)
            relative = '.guanheng-runs/' + digest + '.json'
            if getattr(manifest, 'uses_host_module', False):
                host_script = (Path(__file__).resolve().parents[3] / 'strategies/host/launch.py').resolve().as_posix()
                argument = f'{host_script} run {manifest.id} --settings {relative}'
            else:
                argument = entry + ' --settings ' + relative
            name = values.get('portfolio_name') or manifest.data['name']
            if any("'" in s for s in (expected_group, folder, group_path, python, argument, name)):
                raise ValueError('上游 WatchDog 不支持登记字段包含单引号')
            group = self._group(deadline)
            watches = self._schedules(deadline)
            watch = watches.get(expected_group, {})
            if ((group and group.get('info') != OWNER) or (expected_group in watches and not group)
                    or watch.get('running') or (watch and watch.get('id') != expected_group)):
                raise LookupError('组名已用于其他 WatchDog 登记')
            same = bool(watch and group and group['path'] == group_path and watch.get('folder') == folder
                        and watch.get('path') == python and watch.get('param') == argument)
            if group and type(group.get('running')) is not bool:
                raise LookupError('WatchDog 当前进程状态无法核实')
            if group and group['running']:
                if values.get('run_id'):
                    raise LookupError('WatchDog 策略组已有运行，请核对当前运行')
                if not same:
                    raise LookupError('请先停止当前策略组再更改策略或参数')
                return dict(group_id=expected_group, requested_running=True)
            if group and not self._registered_snapshot(group, watch):
                direct = self._post('qrymon', dict(self.auth, groupid=expected_group), deadline).get('config') or {}
                if self._binding(direct) != self._binding(watch) or not self._pending_registration(group, direct):
                    raise LookupError('WatchDog 原登记归属未核实')
            target = manifest.folder/relative
            target.parent.mkdir(exist_ok=True)
            with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                tmp.write(payload)
            Path(tmp.name).replace(target)
            receipt_path = self._receipt(group_path)
            receipt_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            schedule = dict(active=False, weekflag='0000000', tasks=[dict(active=False) for _ in range(6)])
            config = dict(id=expected_group, path=python, folder=folder, param=argument, group=True,
                          span=1, guard=False, redirect=False, schedule=schedule, mqurl='')
            receipt = dict(group_id=expected_group, path=group_path, name=name, endpoint=self.config['endpoint'],
                           before=self._binding(watch), after=self._binding(config), digest=digest)
            if values.get('run_id'):
                atomic(receipt_path, receipt)
            if not group or group['path'] != group_path or group.get('name') != name:
                self._track_results(expected_group, group_path, changed=True)
                self._post('addgrp', dict(self.auth, groupid=expected_group, name=name, path=group_path,
                           info=OWNER, gtype=manifest.data['engine'], env='product',
                           action='mod' if group else 'add'), deadline)
            if not same:
                actual = self._group(deadline)
                listed = self._schedules(deadline).get(expected_group, {})
                if (not actual or actual.get('running') is not False or actual.get('info') != OWNER
                        or actual.get('path') != group_path or actual.get('name') != name
                        or listed.get('running') or self._binding(listed) != receipt['before']):
                    raise LookupError('WatchDog 组合或调度已变化')
                self._post('cfgmon', dict(self.auth, config=config), deadline)
            registered = self._post('qrymon', dict(self.auth, groupid=expected_group), deadline).get('config') or {}
            actual = self._group(deadline)
            if (not actual or actual.get('running') is not False or actual.get('info') != OWNER
                    or actual.get('path') != group_path or actual.get('name') != name
                    or registered.get('running') or self._binding(registered) != receipt['after']
                    or (self._registered_snapshot(actual, registered) or {}).get('digest') != digest):
                raise LookupError('WT 监控调度、恢复目录或运行状态与登记不一致')
            if monotonic() >= deadline:
                raise TimeoutError()
            if values.get('run_id'):
                # 派发前消耗凭据。丢失 startgrp 回执时，不能把结果未知当作从未启动。
                if read(receipt_path) != receipt:
                    raise LookupError('WatchDog 登记已切换')
                receipt_path.unlink()
            dispatching = True
            self._post('startgrp', dict(self.auth, groupid=expected_group), deadline)
            return dict(group_id=expected_group, requested_running=True)
        except SessionExpired as exc:
            self.auth = None
            if dispatching and values.get('run_id'):
                # -999 在执行前明确拒绝。超时、断网等不确定回复不得恢复此凭据。
                atomic(receipt_path, receipt)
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

    def control(self, deadline, expected_group, action, *, expected_run=None, expected_digest=None):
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
                snapshot = registration.get('snapshot') or {}
                if snapshot.get('run_id') != expected_run or (expected_digest and snapshot.get('digest') != expected_digest):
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
