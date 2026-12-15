"""WtMonSvr 的只读组合视图。浏览器只选择视图和已登记的成员。"""
from hashlib import sha256
import json
from math import isfinite
import re
from time import monotonic

from .wt_monitor_feed import channel_tail, runner_lines
from .native_wt_monitor import NativeWtMonitor, OWNER, SessionExpired


# 原生接口和结果字段均由服务端指定，禁止将原始 WatchDog 配置交给浏览器。
PANELS = {
    'portfolio': {
        'positions': ('qryportpos', 'positions'),
        'trades': ('qryporttrd', 'trades'),
        'rounds': ('qryportrnd', 'rounds'),
        'funds': ('qryportfunds', 'funds'),
        'performance': ('qryportperfs', 'performance'),
        'logs': ('qrylogs', 'content'),
    },
    'strategy': {
        'positions': ('qrypos', 'positions'),
        'signals': ('qrysigs', 'signals'),
        'trades': ('qrytrds', 'trades'),
        'rounds': ('qryrnds', 'rounds'),
        'funds': ('qryfunds', 'funds'),
    },
    'channel': {
        'positions': ('qrychnlpos', 'positions'),
        'orders': ('qrychnlords', 'orders'),
        'trades': ('qrychnltrds', 'trades'),
        'funds': ('qrychnlfund', 'funds'),
    },
}
FIELDS = {
    'positions': 'code long volume price opentime profit maxprofit maxloss',
    'trades': 'time code direction offset action price volume fee localid tradeid orderid',
    'signals': 'gentime code target sigprice',
    'rounds': 'code direct opentime openprice closetime closeprice qty profit',
    'orders': 'time code action total traded price canceled localid orderid',
    'funds': 'date prebalance balance dynbalance closeprofit dynprofit fee available margin deposit withdraw',
    'performance': 'closeprofit dynprofit',
}


def _name(value):
    return isinstance(value, str) and re.fullmatch(r'[\w.+@ -]{1,128}', value) and value not in ('.', '..', 'all')


def _fields(row, fields):
    if not isinstance(row, dict):
        raise ValueError('invalid WT row')
    return {k: v for k in fields.split() if (
        isinstance((v := row.get(k)), (bool, int)) or isinstance(v, float) and isfinite(v)
        or isinstance(v, str) and len(v) <= 128)}


def _rows(scope, panel, member, data):
    fields = FIELDS[panel]
    if panel == 'performance':
        return [dict(code=k, **_fields(v, fields)) for k, v in data.items() if _name(k)]
    if scope == 'channel' and panel == 'funds':
        funds = data.get(member, {})
        return [dict(currency=k, **_fields(v, fields)) for k, v in funds.items() if _name(k)]
    if not isinstance(data, list):
        raise ValueError('invalid WT records')
    if scope == 'channel' and panel == 'positions':
        return [dict(code=row['code'], side=side, **_fields(row[side], 'newvol newavail prevol preavail'))
                for row in data for side in ('long', 'short') if side in row and _name(row['code'])]
    records = []
    for row in data:
        if member and row.get(scope, member) != member:
            raise ValueError('WT member changed')
        projected = _fields(row, fields)
        if not projected:
            raise ValueError('unknown WT row format')
        # WT 的毫秒时间可达 17 位，超过 JavaScript 的精确整数范围。
        for key in ('time', 'gentime', 'opentime', 'closetime', 'orderid', 'tradeid', 'localid'):
            if type(projected.get(key)) is int:
                projected[key] = str(projected[key])
        records.append(projected)
    return records


def _watch(watch):
    schedule = watch.get('schedule') or {}
    mask = schedule.get('weekflag', '')
    return dict(guard=bool(watch.get('guard')) if watch else None,
                active=bool(schedule.get('active')),
                week=mask if re.fullmatch('[01]{7}', mask) else '',
                tasks=[dict(time=t['time'], action=t['action']) for t in schedule.get('tasks', [])
                       if t.get('active') and type(t.get('time')) is int and t.get('action') in (0, 1, 2)])


class MonitorPanels(NativeWtMonitor):
    """独立会话，不与受管启停共用请求锁。"""
    def __init__(self, config_path):
        super().__init__(config_path)
        self.paths = {}

    def _groups(self, deadline):
        return self._visible_groups(deadline)

    def _revision(self, group, watch):
        registration = [self.config['endpoint'], group['id'], group.get('path'), group.get('info'),
                        self._binding(watch)]
        return sha256(json.dumps(registration, sort_keys=True).encode()).hexdigest()

    def _query(self, deadline, group_id, scope, panel, member):
        groups = self._groups(deadline)
        bound = self.config['group_id']
        if not group_id:
            group_id = bound if bound in groups else next(iter(groups), '')
        result = dict(groups=list(groups), group_id=group_id, strategies=[], channels=[], rows=[],
                      state='empty', member='', total=0)
        if group_id not in groups:
            return dict(result, state='missing' if group_id else 'empty')
        group = groups[group_id]
        args = dict(self.auth, groupid=group_id)
        watch = self._post('qrymon', args, deadline).get('config') or {}
        revision = self._revision(group, watch)
        running = group.get('running')
        result.update(revision=revision, watch=_watch(watch),
                      running=running if type(running) is bool and (running or watch) else None)
        if group.get('info') == OWNER:
            if group_id == bound and self._pending_registration(group, watch):
                return dict(result, state='pending')
            if not self._registered_snapshot(group, watch):
                raise ValueError('WT registration incomplete')
        # DataMgr 按组名缓存目录 60 秒。进程重启时也要隔离受管恢复目录。
        key = (self.config['endpoint'], group_id)
        previous = self.paths.get(key)
        if previous is None or previous[0] != group['path']:
            wait = previous is not None or (group.get('info') == OWNER and group['path'] != watch.get('folder'))
            self.paths[key] = (group['path'], monotonic() + (61 if wait else 0))
        if monotonic() < self.paths[key][1]:
            return dict(result, state='pending')
        for route, field in [('qrystras', 'strategies'), ('qrychnls', 'channels')]:
            names = self._post(route, args, deadline)[field]
            if not isinstance(names, list):
                raise ValueError('invalid WT members')
            result[field] = [s for s in names if _name(s)]
        if scope != 'portfolio':
            names = result['strategies' if scope == 'strategy' else 'channels']
            member = member or next(iter(names), '')
            if member not in names:
                return dict(result, state='member_missing' if member else 'no_member')
            args[scope + 'id'] = member
            result['member'] = member
        route, field = PANELS[scope][panel]
        try:
            if panel == 'logs':
                rows = runner_lines(self._post(route, dict(self.auth, id=group_id, type='Runner'), deadline)[field])
            else:
                if scope == 'channel' and panel in ('orders','trades') and group.get('info') == OWNER:
                    data = channel_tail(group['path'], member, panel)
                    result['local_channel'] = True
                else:
                    data = self._post(route, args, deadline)[field]
                rows = _rows(scope, panel, member, data)
        except SessionExpired:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            rows = None
        latest = self._groups(deadline).get(group_id)
        current = self._post('qrymon', dict(self.auth, groupid=group_id), deadline).get('config') or {}
        if not latest or self._revision(latest, current) != revision:
            return dict(result, state='pending', strategies=[], channels=[], member='')
        if rows is None:
            return dict(result, state='unavailable')
        limit = 200 if panel in ('trades', 'orders', 'signals', 'rounds') else 5000
        return dict(result, state='ready', rows=rows[-limit:], total=len(rows))

    def query(self, deadline, group_id, scope, panel, member):
        if panel not in PANELS.get(scope, {}) or (scope == 'portfolio' and member):
            raise ValueError('invalid WT panel')
        if not self.lock.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError()
        try:
            self._connect(deadline)
            try:
                return self._query(deadline, group_id, scope, panel, member)
            except SessionExpired:
                self._login(deadline)
                return self._query(deadline, group_id, scope, panel, member)
        finally:
            self.lock.release()
