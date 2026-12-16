"""Managed WT portfolios. Each native group owns an independent controller and run history."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
from time import monotonic, time
from uuid import uuid4
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .backtest_jobs import STRATEGY_ID, demo_manifest, strategy_version
from .job_publication import atomic, read
from .native_wt_monitor import NativeWtMonitor
from .run_admission import problem
from .strategy_control import StrategyControl, OperationRequest, PreviewRequest
from .strategy_manifest import RunOptions

CHINA = timezone(timedelta(hours=8))
CLOCK = r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$'
OBSERVATION_GRACE_SECONDS = 60


def has_portfolio_allocation(root, uid):
    if root is None:
        return False
    prefix = uid + '/'
    try:
        try:
            accounts = list((root.parent / 'allocation').iterdir())
        except FileNotFoundError:
            return False
        for account in accounts:
            if not re.fullmatch('[0-9a-f]{64}', account.name):
                continue
            path = account / 'ledger.sqlite'
            if not path.exists():
                continue
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.5)) as db:
                if db.execute('SELECT 1 FROM members WHERE substr(id, 1, ?) = ? LIMIT 1',
                              (len(prefix), prefix)).fetchone() is not None:
                    return True
    except (sqlite3.Error, OSError):
        raise problem(409, 'allocation_unverified', '无法核实组合分账，请先检查本地仿真账本') from None
    return False


class Member(RunOptions):
    name: str = Field(pattern=r'^[a-zA-Z][a-zA-Z0-9_]{0,39}$')


class Definition(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(pattern=r"^[\w .+-]{1,48}$")
    strategy: str = Field(pattern=STRATEGY_ID)
    members: list[Member] = Field(default_factory=list, max_length=15)
    weekdays: str = Field(default='0111110', pattern=r'^[01]{7}$')
    start: str | None = Field(default=None, pattern=CLOCK)
    stop: str | None = Field(default=None, pattern=CLOCK)
    guard: bool = False
    revision: str = ''

    @model_validator(mode='after')
    def validate_group(self):
        if not self.name.strip() or len({self.strategy, *(m.name for m in self.members)}) != 1+len(self.members):
            raise ValueError('组合名不能为空，成员编号不能重复')
        if self.start and self.stop and self.start >= self.stop or '1' not in self.weekdays:
            raise ValueError('请选择执行日并确保启动早于停止')
        return self


class Groups:
    def __init__(self, base):
        self.base = base
        self.gate = base.admission
        self.controls = {}
        self.path = self.gate.root/'groups.json' if self.gate.root else None
        base.groups = self

    def rows(self):
        return (read(self.path) or {}) if self.path else {}

    def primary(self):
        return self.base.monitor.bound_group() if self.base.monitor else None

    def controller(self, group):
        if group == self.primary():
            return self.base
        if group not in self.controls:
            base = self.base
            monitor = NativeWtMonitor(base.monitor.config_path, selected_group=group)
            control = StrategyControl(base.settings, monitor, self.gate, base.preflight,
                                      runs_root=base.runs_root, config_version=base.config_version)
            control.groups = self
            self.controls[group] = control
        return self.controls[group]

    def select(self, group):
        with self.gate.lock:
            if group == self.primary() or group in self.rows():
                return self.controller(group)
        raise problem(403, 'group_denied', '未登记此组合')

    def all(self):
        with self.gate.lock:
            return [self.base, *(self.controller(g) for g in self.rows() if g != self.primary())]

    def slots(self):
        monitor = self.base.monitor
        if not monitor or not monitor.control_enabled() or not self.path:
            return []
        ids = monitor.group_ids(monotonic()+2) if hasattr(monitor, 'group_ids') else []
        return [g for g in ids or [self.primary()] if g and re.fullmatch(STRATEGY_ID, g)]

    def public(self):
        rows = self.rows()
        return dict(slots=self.slots(), groups={k: dict(v['definition'], revision=v['revision'],
                    alert=v.get('alert'), armed=bool(v.get('arm'))) for k, v in rows.items()})

    @staticmethod
    def assemble(manifest, spec):
        if spec.members and (manifest.data['id'] == 'resonance_v1' or
                             manifest.data['online'].get('multi_instance') is not True):
            raise ValueError('此策略入口不支持共享账户的多实例运行')
        return [dict(manifest.settings(m), instance_name=m.name) for m in spec.members]

    def attach(self, group, manifest, values):
        row = self.rows().get(group)
        if not row:
            return
        spec = Definition.model_validate(row['definition'])
        if spec.strategy != values['strategy'] or strategy_version(manifest) != row['strategy_version']:
            raise problem(409, 'wrong_group', '请选择组合登记的策略版本')
        try:
            values.update(portfolio_id=group, portfolio_name=spec.name, portfolio_uid=row['uid'], group_revision=row['revision'],
                          members=self.assemble(manifest, spec))
        except ValueError as exc:
            raise problem(409, 'invalid_member', str(exc)) from exc

    def save(self, group, revision, spec=None):
        if group not in self.slots():
            raise problem(403, 'group_denied', '请使用 WT 监控已授权的组合编号')
        with self.gate.lock:
            control = self.controller(group)
        with control.group_lock:
            current = control.current_run(monotonic()+3)
            with self.gate.lock:
                self.gate.require_open()
                rows = self.rows()
                old = rows.get(group, {})
                if (not control.authorized(group) or old.get('revision', '') != revision
                        or current['state'] not in ('unregistered', 'stopped')
                        or any(r['group_id'] == group for r in control.pending())):
                    raise problem(409, 'group_changed', '请刷新组合并确认已停止且没有未决操作')
                if not old and current['state'] != 'unregistered':
                    raise problem(409, 'occupied', '该编号已有原生登记，不可接管')
                if spec is None:
                    if not old:
                        raise problem(404, 'unknown_group', '此组合不存在')
                    # The UID is also the ledger namespace. A new definition cannot recover these books.
                    if has_portfolio_allocation(control.runs_root, old['uid']):
                        raise problem(409, 'allocation_exists', '此组合仍有分账成员，请保留组合以恢复原账本')
                    if current['state'] == 'stopped':
                        control.monitor.remove_owned(monotonic()+3, current['run_id'])
                    del rows[group]
                else:
                    manifest = demo_manifest(control.strategy_root, spec.strategy, 'online')
                    self.assemble(manifest, spec)
                    rows[group] = dict(uid=old.get('uid') or uuid4().hex, revision=uuid4().hex, definition=spec.model_dump(exclude={'revision'}),
                                       strategy_id=spec.strategy, strategy_version=strategy_version(manifest),
                                       directory=manifest.folder.relative_to(control.strategy_root.resolve()).as_posix())
                self.path.parent.mkdir(parents=True, exist_ok=True)
                atomic(self.path, rows)
                with control.memory_lock:
                    control.previews.clear()
                return dict(saved=True)

    def event(self, group, revision, expected=None, **updates):
        with self.gate.lock:
            rows = self.rows()
            if expected is not None and rows.get(group) != expected:
                return
            if group in rows and rows[group]['revision'] == revision:
                rows[group].update(updates)
                atomic(self.path, rows)

    def reserve_writer(self, group, mode):
        # Called under the admission lock, before publishing the operation.
        # All managed groups currently use the same strategy connection.
        if mode == 'read_only':
            return
        if any(r['group_id'] != group and r['action'] == 'start' for r in self.base.pending()):
            raise problem(409, 'writer_pending', '其他组合仍有未核实的启动操作')
        deadline = monotonic() + 3
        for controller in self.all():
            if controller.monitor.bound_group() == group:
                continue
            current = controller.current_run(deadline, reconcile=False)
            if current['state'] in ('unregistered', 'stopped'):
                continue
            if (current['state'] == 'running' and current['run_id'] and any(
                    r['run_id'] == current['run_id'] and r['action'] == 'start'
                    and r['group_id'] == current['group_id'] and r.get('execution_mode') == 'read_only'
                    for r in controller.records())):
                continue
            raise problem(409, 'account_busy', '同一账户仅允许一个可写组合，请先核对其他组合')

    def submitted(self, body, preview, run, automatic):
        row = self.rows().get(body.group_id)
        if preview:
            self.reserve_writer(body.group_id, preview['summary']['preflight']['execution_mode'])
        if not row:
            return
        if body.action == 'stop':
            if not automatic:
                self.event(body.group_id, row['revision'], arm=None, alert=None)
            return
        summary = preview['summary']
        if summary.get('group_revision') != row['revision']:
            raise problem(409, 'group_changed', '组合已修改，请重新预览')
        spec = row['definition']
        arm = None
        if spec['start'] or spec['stop'] or spec['guard']:
            if not preview.get('pin') or summary['preflight']['execution_mode'] not in ('read_only', 'local_paper'):
                raise problem(409, 'manual_only', '柜台可写或身份未核实，须先关闭自动任务')
            arm = dict(pin=preview['pin'], run=run, seen=False, created=time(),
                       settings={k: summary[k] for k in ('instruments', 'benchmarks', 'parameters')},
                       config=summary['configuration_version'], retried=False)
        self.event(body.group_id, row['revision'], arm=arm, alert=None)

    def tick(self, now=None, *, stopping=None):
        now = now or datetime.now(CHINA)
        for group, row in self.rows().items():
            if stopping is not None and stopping.is_set():
                return
            if not row.get('arm'):
                continue
            try:
                self.check(group, row, now)
            except (OSError, RuntimeError, HTTPException, ValueError, KeyError, TypeError):
                self.event(group, row['revision'], expected=row, alert='自动任务暂停，请核对监控、运行身份和交易路由', arm=None)

    def check(self, group, row, now):
        control = self.select(group)
        arm, spec, rev = row['arm'], row['definition'], row['revision']
        stamp = now.strftime('%Y%m%d %H:%M')
        due = spec['weekdays'][int(now.strftime('%w'))] == '1' and row.get('last') != stamp
        current = control.current_run(monotonic()+3)
        state = current['state']
        if current.get('target_conflict') or current.get('run_id') not in (None, arm['run']):
            raise ValueError('Run target changed')
        if arm.get('stop_pending'):
            if state == 'stopped' and current['run_id'] == arm['run']:
                self.event(group, rev, expected=row, arm=dict(arm, stop_pending=None, seen=False, parked=True))
            elif state == 'unregistered' or time()-arm['stop_pending'] >= OBSERVATION_GRACE_SECONDS:
                raise ValueError('Stop not confirmed')
            return
        delayed_stop = arm.get('delayed_stop')
        scheduled_stop = stamp if due and stamp[-5:] == spec['stop'] else delayed_stop
        uncertain_since = arm.get('uncertain_since')
        if uncertain_since is not None and time()-uncertain_since >= OBSERVATION_GRACE_SECONDS:
            raise ValueError('Run observation did not recover')
        if state in ('unknown', 'starting', 'stopping', 'awaiting_report'):
            if uncertain_since is None or scheduled_stop != delayed_stop:
                self.event(group, rev, expected=row, arm=dict(arm, uncertain_since=uncertain_since or time(),
                                                             delayed_stop=scheduled_stop))
            return
        if current.get('run_id') != arm['run'] or state not in ('running', 'stopped'):
            raise ValueError('Unverified run')
        arm = {key: value for key, value in arm.items() if key not in ('uncertain_since', 'delayed_stop')}
        action = None
        if scheduled_stop:
            action = 'stop'
        elif due and stamp[-5:] == spec['start']:
            action = 'start'
        retry = False
        if state == 'running':
            if arm.get('parked'):
                raise ValueError('Unexpected running process')
            if action != 'stop':
                if not arm['seen'] or arm != row['arm']:
                    self.event(group, rev, expected=row, arm=dict(arm, seen=True))
                return
            op = OperationRequest(action='stop', operation_id=uuid4(), run_id=arm['run'], group_id=group)
        else:
            if action == 'stop':
                self.event(group, rev, expected=row, arm=dict(arm, seen=False, parked=True), last=scheduled_stop)
                return
            if action != 'start':
                if not arm['seen']:
                    if arm != row['arm']:
                        self.event(group, rev, expected=row, arm=arm)
                    return
                if not spec['guard'] or arm['retried']:
                    self.event(group, rev, expected=row, alert='策略进程意外退出，请核对日志', arm=None)
                    return
                retry = True
            if control.version() != arm['config']:
                raise ValueError('Deployment configuration has changed')
            preview = PreviewRequest(group_id=group, strategy=spec['strategy'], version=row['strategy_version'],
                                     tab_id=uuid4(), **arm['settings'])
            result = control.preview(preview, 'scheduler')
            with control.memory_lock:
                item = control.previews[result['preview_id']]
                if result['blockers'] or item['pin'] != arm['pin']:
                    raise ValueError('Account or deployment changed')
            op = OperationRequest(action='start', operation_id=uuid4(), preview_id=result['preview_id'],
                                  tab_id=preview.tab_id, group_id=group)
        with self.gate.lock:
            if self.rows().get(group) != row:
                return
            self.gate.require_open()
            control.submit(op, 'scheduler', automatic=True)
            if op.action == 'stop':
                self.event(group, rev, last=scheduled_stop, arm=dict(arm, seen=False, stop_pending=time()))
            else:
                updated = self.rows()[group]['arm']
                self.event(group, rev, last=stamp, arm=dict(updated, retried=retry))
