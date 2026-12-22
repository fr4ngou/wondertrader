"""Managed WT portfolios. Each native group owns an independent controller and run history."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
from time import monotonic, time
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .backtest_jobs import STRATEGY_ID, demo_manifest, strategy_version
from .job_publication import atomic, read
from .native_wt_monitor import NativeWtMonitor
from .process_evidence import identity
from .run_admission import problem
from .strategy_control import OperationRequest, StrategyControl
from .strategy_manifest import RunOptions

CHINA = timezone(timedelta(hours=8))
CLOCK = r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$'
OBSERVATION_GRACE_SECONDS = 60
MARKET_DRAIN_TIME = '15:05'


def readers_stopped(work):
    # Independent CLI launches may have a different state root. The storage
    # root is shared by all Readers, including processes not owned by WatchDog.
    try:
        entries = list((work / 'strategy-readers').iterdir())
    except FileNotFoundError:
        return True
    for path in entries:
        if path.suffix != '.json':
            continue
        record = read(path)
        if record is None:
            continue
        pid, created = record.get('pid'), record.get('process_created')
        if (path.is_symlink() or record.get('reader_id', record.get('run_id')) != path.stem or type(pid) is not int
                or not 0 < pid < 2**31 or not isinstance(created, str) or not created):
            return False
        if identity(pid, expected_created=created) is not None:
            return False
        path.unlink(missing_ok=True)
    return True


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
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as db:
                if (
                    db.execute(
                        'SELECT 1 FROM members WHERE substr(id, 1, ?) = ? LIMIT 1',
                        (len(prefix), prefix),
                    ).fetchone()
                    is not None
                ):
                    return True
    except (sqlite3.Error, OSError):
        raise problem(409, 'allocation_unverified', '无法核实组合分账，请先检查账户分账账本') from None
    return False


class Member(RunOptions):
    strategy: str | None = Field(default=None, pattern=STRATEGY_ID)
    version: str | None = Field(default=None, max_length=64)
    name: str = Field(pattern=r'^[a-zA-Z][a-zA-Z0-9_]{0,39}$')


class Definition(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(pattern=r'^[\w .+-]{1,48}$')
    strategy: str = Field(pattern=STRATEGY_ID)
    members: list[Member] = Field(default_factory=list, max_length=15)
    weekdays: str = Field(default='0111110', pattern=r'^[01]{7}$')
    start: str | None = Field(default=None, pattern=CLOCK)
    stop: str | None = Field(default=None, pattern=CLOCK)
    guard: bool = False
    revision: str = ''

    @model_validator(mode='after')
    def validate_group(self):
        if not self.name.strip() or len({self.strategy, *(m.name for m in self.members)}) != 1 + len(self.members):
            raise ValueError('组合名不能为空，成员编号不能重复')
        if (self.start and self.stop and self.start >= self.stop) or '1' not in self.weekdays:
            raise ValueError('请选择执行日并确保启动早于停止')
        return self


class Groups:
    def __init__(self, base):
        self.base = base
        self.gate = base.admission
        self.controls = {}
        self.path = self.gate.root / 'groups.json' if self.gate.root else None
        self.daily_path = self.gate.root / 'daily-primary.json' if self.gate.root else None
        base.groups = self

    def rows(self):
        return (read(self.path) or {}) if self.path else {}

    def scheduled(self):
        # A directly managed primary slot has no group definition. Its restart
        # evidence must not give it a portfolio ID or change its recovery path.
        daily = (read(self.daily_path) or {}) if self.daily_path and self.base.settings.collection_enabled else {}
        return {**{k: v for k, v in daily.items() if k == self.primary()}, **self.rows()}

    def market(self):
        cfg = read(Path(self.base.settings.market_data_config))
        if not cfg or not cfg.get('storage_root') or not Path(cfg['storage_root']).is_absolute():
            raise ValueError('未配置行情存储目录')
        return cfg

    @staticmethod
    def drain_marker(cfg, now):
        work = Path(cfg['storage_root']) / 'work'
        day = now.strftime('%Y%m%d')
        if (work / f'strategy-recovery-required-{day}').is_file():
            return work / f'strategy-recovered-{day}'
        if now.strftime('%H:%M') >= MARKET_DRAIN_TIME or (work / f'strategy-drain-request-{day}').is_file():
            return work / f'strategy-drained-{day}'
        return None

    @staticmethod
    def data_ready(cfg, now):
        return (Path(cfg['storage_root']) / 'work' / f'strategy-data-ready-{now:%Y%m%d}').is_file()

    def primary(self):
        return self.base.monitor.bound_group() if self.base.monitor else None

    def controller(self, group):
        if group == self.primary():
            return self.base
        if group not in self.controls:
            base = self.base
            monitor = NativeWtMonitor(base.monitor.config_path, selected_group=group)
            control = StrategyControl(
                base.settings,
                monitor,
                self.gate,
                base.runtime_probe,
                runs_root=base.runs_root,
                config_version=base.config_version,
            )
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
        ids = monitor.group_ids(monotonic() + 2) if hasattr(monitor, 'group_ids') else []
        return [g for g in ids or [self.primary()] if g and re.fullmatch(STRATEGY_ID, g)]

    def public(self):
        rows = self.rows()
        return dict(
            slots=self.slots(),
            groups={
                k: dict(v['definition'], revision=v['revision'], alert=v.get('alert'), armed=bool(v.get('arm')))
                for k, v in rows.items()
            },
        )

    def assemble(self, manifest, spec):
        return manifest.resolve_members([m.model_dump() for m in spec.members], self.base.strategy_root)

    def attach(self, group, manifest, values):
        row = self.rows().get(group)
        if not row:
            return
        spec = Definition.model_validate(row['definition'])
        if spec.strategy != values['strategy'] or strategy_version(manifest) != row['strategy_version']:
            raise problem(409, 'wrong_group', '请选择组合登记的策略版本')
        try:
            values.update(
                portfolio_id=group,
                portfolio_name=spec.name,
                portfolio_uid=row['uid'],
                group_revision=row['revision'],
                members=self.assemble(manifest, spec),
            )
        except ValueError as exc:
            raise problem(409, 'invalid_member', str(exc)) from exc

    def save(self, group, revision, spec=None):
        if group not in self.slots():
            raise problem(403, 'group_denied', '请使用 WT 监控已授权的组合编号')
        with self.gate.lock:
            control = self.controller(group)
        with control.group_lock:
            current = control.current_run(monotonic() + 3)
            with self.gate.lock:
                self.gate.require_open()
                rows = self.rows()
                old = rows.get(group, {})
                if (
                    not control.authorized(group)
                    or old.get('revision', '') != revision
                    or current['state'] not in ('unregistered', 'stopped')
                    or any(r['group_id'] == group for r in control.pending())
                ):
                    raise problem(409, 'group_changed', '请刷新组合并确认已停止且没有未决操作')
                if not old and current['state'] != 'unregistered':
                    raise problem(409, 'occupied', '该编号已有原生登记，不可接管')
                if spec is None:
                    if not old:
                        raise problem(404, 'unknown_group', '此组合不存在')
                    if has_portfolio_allocation(control.runs_root, old['uid']):
                        raise problem(409, 'allocation_exists', '此组合仍有分账成员，请保留组合以恢复原账本')
                    if current['state'] == 'stopped':
                        if current.get('launch_source') == 'cli':
                            wd = control.monitor.registration(monotonic() + 3)
                            if wd.get('registered') and wd.get('running') is False:
                                wd_run = (wd.get('snapshot') or {}).get('run_id')
                                control.monitor.remove_owned(monotonic() + 3, wd_run)
                        else:
                            control.monitor.remove_owned(monotonic() + 3, current['run_id'])
                    del rows[group]
                else:
                    manifest = demo_manifest(control.strategy_root, spec.strategy, 'online')
                    resolved = self.assemble(manifest, spec)
                    for member, values in zip(spec.members, resolved):
                        member.version = values['strategy_version']
                    rows[group] = dict(
                        uid=old.get('uid') or uuid4().hex,
                        revision=uuid4().hex,
                        definition=spec.model_dump(exclude={'revision'}),
                        strategy_id=spec.strategy,
                        strategy_version=strategy_version(manifest),
                        directory=manifest.folder.relative_to(control.strategy_root.resolve()).as_posix(),
                        **(
                            {'primary_settings': old['primary_settings']}
                            if 'primary_settings' in old and old.get('strategy_id') == spec.strategy
                            else {}
                        ),
                    )
                self.path.parent.mkdir(parents=True, exist_ok=True)
                atomic(self.path, rows)
                return dict(saved=True)

    def event(self, group, revision, expected=None, **updates):
        with self.gate.lock:
            path = self.daily_path if revision.startswith('daily-') else self.path
            rows = read(path) or {}
            if expected is not None and rows.get(group) != expected:
                return
            if group in rows and rows[group]['revision'] == revision:
                rows[group].update(updates)
                atomic(path, rows)

    def reserve_writer(self, group, mode):
        if mode == 'read_only':
            return
        if any(r['group_id'] != group and r['action'] == 'start' for r in self.base.pending()):
            raise problem(409, 'writer_pending', '其他组合仍有未核实的启动操作')
        for live_cli in self.base.discover_all_live_cli_runs():
            if live_cli.get('group_id') == group:
                continue
            if live_cli.get('execution_mode') != 'read_only':
                raise problem(409, 'account_busy', '检测到活跃的可写命令行策略，同一账户仅允许一个可写组')
        deadline = monotonic() + 3
        for controller in self.all():
            if controller.monitor.bound_group() == group:
                continue
            current = controller.current_run(deadline, reconcile=False)
            if current['state'] in ('unregistered', 'stopped'):
                continue
            if current['state'] in ('starting', 'awaiting_report'):
                raise problem(409, 'writer_pending', '其他组合仍在启动，等待核实执行方式')
            if current['state'] == 'running' and (
                current.get('execution_mode') == 'read_only'
                or (
                    current['run_id']
                    and any(
                        r['run_id'] == current['run_id']
                        and r['action'] == 'start'
                        and r['group_id'] == current['group_id']
                        and r.get('execution_mode') == 'read_only'
                        for r in controller.records()
                    )
                )
            ):
                continue
            raise problem(409, 'account_busy', '同一账户仅允许一个可写组合，请先核对其他组合')

    def submitted(self, body, launch_plan, run, automatic):
        row = self.rows().get(body.group_id)
        collection = self.base.settings.collection_enabled
        if launch_plan is not None:
            if collection:
                try:
                    cfg, now = self.market(), datetime.now(CHINA)
                    marker = self.drain_marker(cfg, now)
                    ready = self.data_ready(cfg, now)
                except (OSError, TypeError, ValueError) as exc:
                    raise problem(503, 'market_unverified', '无法核实行情存储目录，暂停策略启动') from exc
                if marker:
                    raise problem(409, 'market_closing', '正在等待盘中缓存清理或已收盘，请稍后或下一交易日再启动')
                if not ready:
                    raise problem(409, 'market_not_ready', '采集器尚未核对当天的盘中缓存，请稍后重试')
            self.reserve_writer(body.group_id, launch_plan['target_info']['execution_mode'])
        direct = not row and collection and body.group_id == self.primary()
        if not row and not direct:
            return
        if body.action == 'stop':
            if not automatic:
                if direct:
                    self.daily_path.unlink(missing_ok=True)
                else:
                    self.event(body.group_id, row['revision'], arm=None, alert=None)
            return
        values = launch_plan['values']
        target_info = launch_plan['target_info']
        if direct:
            row = dict(
                revision='daily-' + run,
                definition=Definition(name='WT', strategy=values['strategy']).model_dump(),
                strategy_version=launch_plan['version'],
            )
        elif values.get('group_revision') != row['revision']:
            raise problem(409, 'group_changed', '组合已修改，请刷新后重试')
        spec = row['definition']
        primary_settings = {k: values[k] for k in ('instruments', 'benchmarks', 'parameters')}
        arm = None
        mode = target_info['execution_mode']
        live = mode == 'qmt_counter'
        if live and spec['guard']:
            raise problem(409, 'manual_only', '实盘仅支持正常收盘后次交易日恢复，请关闭异常重启')
        eligible = target_info.get('automation_pin') and (mode in ('read_only', 'local_paper') or (collection and live))
        if spec['start'] or spec['stop'] or spec['guard'] or (collection and eligible):
            if not eligible:
                raise problem(409, 'manual_only', '请先核实账户身份，实盘次日恢复还需启用托管采集')
            if automatic and values.get('inventory'):
                raise problem(409, 'manual_only', '首次持仓接管分账须由人工确认启动')
            arm = dict(
                pin=target_info['automation_pin'],
                run=run,
                seen=False,
                created=time(),
                settings=primary_settings,
                config=launch_plan['config_version'],
                retried=False,
            )
            if live:
                # Only a confirmed close can park this run. A clock match alone
                # must never turn an unconfirmed exit into a live restart.
                arm['live_day'] = now.strftime('%Y%m%d')
        if direct:
            self.daily_path.parent.mkdir(parents=True, exist_ok=True)
            atomic(self.daily_path, {body.group_id: dict(row, arm=arm)})
            return
        self.event(
            body.group_id,
            row['revision'],
            arm=arm,
            alert=None,
            primary_settings=primary_settings,
        )

    def drain(self, marker, now, stopping):
        # The Writer is a separate process. Only a fresh stopped observation,
        # never the acceptance of a stop request, authorizes its DMB cleanup.
        if marker.is_file():
            return
        # Close the shared admission gate before scanning live processes.
        # Recovery already has its own gate set by the collector.
        if marker.name.startswith('strategy-drained-'):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.with_name(f'strategy-drain-request-{now:%Y%m%d}').touch()
        if not self.base.monitor and self.rows():
            return
        clear = True
        for control in self.all():
            if stopping is not None and stopping.is_set():
                return
            current = control.current_run(monotonic() + 3)
            group, run = current.get('group_id'), current.get('run_id')
            if current.get('target_conflict') or current['state'] not in ('running', 'stopped', 'unregistered'):
                clear = False
                continue
            with self.gate.lock:
                row = self.scheduled().get(group)
                arm = (row or {}).get('arm') or {}
                matched = run and arm.get('run') == run
                if current['state'] == 'running':
                    clear = False
                    if (not run or current.get('launch_source') == 'cli' or not control.authorized(group)
                            or any(r['group_id'] == group for r in control.pending())
                            or (matched and arm.get('stop_pending'))):
                        continue
                    op = OperationRequest(action='stop', operation_id=uuid4(), group_id=group, run_id=run)
                    control.submit(op, 'scheduler', automatic=True)
                    if matched:
                        self.event(group, row['revision'], expected=row,
                                   arm=dict(arm, stop_pending=time(), stop_operation_id=op.operation_id.hex))
                elif matched and not arm.get('parked') and current['state'] == 'stopped':
                    self.confirm_stop(group, row, current)
        with self.gate.lock:
            if (clear and not self.base.pending() and not self.base.discover_all_live_cli_runs()
                    and readers_stopped(marker.parent)
                    and self.drain_marker(self.market(), now) == marker):
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch(exist_ok=False)

    def confirm_stop(self, group, row, current):
        # An exited process releases its mappings even on a crash. Only a
        # confirmed drain authorizes a subsequent automated restart.
        arm = row['arm']
        operation = arm.get('stop_operation_id')
        if (not current.get('last_error') and current.get('run_id') == arm['run']
                and (current.get('daily_stop') or (operation and current.get('stop_operation_id') == operation))):
            self.event(group, row['revision'], expected=row,
                       arm=dict(arm, stop_pending=None, seen=False, parked=True))
        else:
            self.event(group, row['revision'], expected=row, arm=None, alert='未确认策略正常排空，自动启动已暂停')

    def tick(self, now=None, *, stopping=None):
        now = now or datetime.now(CHINA)
        rows = self.scheduled()
        if self.base.settings.collection_enabled:
            cfg = self.market()
            marker = self.drain_marker(cfg, now)
            if marker:
                self.drain(marker, now, stopping)
                return
            if not any(r.get('arm') for r in rows.values()):
                return
            from strategies.market_data import local_days

            try:
                trading = local_days(read(Path(cfg['calendar_file'])) or {}, now.date(), now.date())
            except (KeyError, TypeError, ValueError, OSError):
                return
            if not trading:
                return
        for group, row in rows.items():
            if stopping is not None and stopping.is_set():
                return
            if not row.get('arm'):
                continue
            try:
                self.check(group, row, now)
            except (OSError, RuntimeError, HTTPException, ValueError, KeyError, TypeError) as error:
                # Recovery may start while an automatic launch is probing QMT.
                # No request was accepted; keep the parked run for the next tick.
                code = error.detail.get('code') if isinstance(error, HTTPException) and isinstance(error.detail, dict) else None
                # Concurrent morning starts may include a read-only group.
                # Wait for its report and recheck exclusivity on the next tick.
                if code in ('market_closing', 'market_not_ready') or (
                        code == 'writer_pending' and self.base.settings.collection_enabled):
                    continue
                if code == 'proxy_probe_failed' and self.base.settings.collection_enabled:
                    delay = min(60, 2 * row['arm'].get('probe_delay', 3))
                    self.event(group, row['revision'], expected=row,
                               arm=dict(row['arm'], probe_delay=delay, probe_after=time() + delay),
                               alert='等待 QMT Proxy 就绪，稍后重新核实交易路由')
                    continue
                self.event(group, row['revision'], expected=row, alert='自动任务暂停，请核对监控、运行身份和交易路由', arm=None)

    def check(self, group, row, now):
        control = self.select(group)
        arm, spec, rev = row['arm'], row['definition'], row['revision']
        stamp = now.strftime('%Y%m%d %H:%M')
        due = spec['weekdays'][int(now.strftime('%w'))] == '1' and row.get('last') != stamp
        current = control.current_run(monotonic() + 3)
        state = current['state']
        if current.get('target_conflict') or current.get('run_id') not in (None, arm['run']):
            raise ValueError('Run target changed')
        if (state == 'stopped' and current.get('daily_stop') and current['run_id'] == arm['run']
                and self.base.settings.collection_enabled):
            # Host fallback ran while the Web scheduler was offline. Resume only
            # after the matching process was confirmed gone by current_run().
            arm = dict(arm, stop_pending=None, seen=False, parked=True)
        if arm.get('stop_pending'):
            if state == 'stopped' and current['run_id'] == arm['run']:
                self.confirm_stop(group, row, current)
            elif state == 'unregistered' or time() - arm['stop_pending'] >= OBSERVATION_GRACE_SECONDS:
                raise ValueError('Stop not confirmed')
            return
        delayed_stop = arm.get('delayed_stop')
        scheduled_stop = stamp if due and stamp[-5:] == spec['stop'] else delayed_stop
        uncertain_since = arm.get('uncertain_since')
        if uncertain_since is not None and time() - uncertain_since >= OBSERVATION_GRACE_SECONDS:
            raise ValueError('Run observation did not recover')
        if state in ('unknown', 'starting', 'stopping', 'awaiting_report'):
            if uncertain_since is None or scheduled_stop != delayed_stop:
                self.event(
                    group,
                    rev,
                    expected=row,
                    arm=dict(arm, uncertain_since=uncertain_since or time(), delayed_stop=scheduled_stop),
                )
            return
        if current.get('run_id') != arm['run'] or state not in ('running', 'stopped'):
            raise ValueError('Unverified run')
        if current.get('last_error') and state == 'stopped':
            raise ValueError('Previous launch failed')
        arm = {key: value for key, value in arm.items() if key not in ('uncertain_since', 'delayed_stop')}
        action = None
        if scheduled_stop:
            action = 'stop'
        elif 'live_day' not in arm and due and stamp[-5:] == spec['start']:
            action = 'start'
        elif (self.base.settings.collection_enabled and due and arm.get('parked')
              and (spec['start'] or '09:00') <= stamp[-5:] < min(spec['stop'] or '15:00', '15:00')):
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
            if 'live_day' in arm:
                if not self.base.settings.collection_enabled or spec['guard']:
                    raise ValueError('Live restart requires a managed trading day')
                if not arm.get('parked'):
                    self.confirm_stop(group, row, current)
                    return
                if stamp[:8] <= arm['live_day']:
                    return
            if action == 'stop':
                if self.base.settings.collection_enabled and not arm.get('parked'):
                    self.confirm_stop(group, row, current)
                    return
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
            if self.base.settings.collection_enabled and not self.data_ready(self.market(), now):
                return
            if time() < arm.get('probe_after', 0):
                return
            if control.version() != arm['config']:
                raise ValueError('Deployment configuration has changed')

            from strategies.host.runner import extract_allocation_seeds

            op = OperationRequest(
                action='start',
                operation_id=uuid4(),
                group_id=group,
                strategy=spec['strategy'],
                version=row['strategy_version'],
                expected_execution_mode='qmt_counter' if 'live_day' in arm else None,
                **arm['settings'],
            )
            manifest, _, resolved_vals = control._resolve(op, current)
            alloc_seeds = extract_allocation_seeds(manifest, resolved_vals, resolved_vals.get('portfolio_uid') or group)
            target_info = control.probe_deployment_target(manifest, resolved_vals, alloc_seeds, strict=True)
            allowed = ('qmt_counter',) if 'live_day' in arm else ('read_only', 'local_paper')
            if (target_info['execution_mode'] not in allowed or not arm.get('pin')
                    or target_info.get('automation_pin') != arm['pin']):
                raise ValueError('Account or deployment changed')
        with self.gate.lock:
            if self.scheduled().get(group) != row:
                return
            self.gate.require_open()
            control.submit(
                op,
                'scheduler',
                automatic=True,
                expected_automation_pin=arm['pin'] if op.action == 'start' else None,
            )
            if op.action == 'stop':
                self.event(group, rev, last=scheduled_stop,
                           arm=dict(arm, seen=False, stop_pending=time(), stop_operation_id=op.operation_id.hex))
            else:
                updated = self.scheduled()[group]
                self.event(group, updated['revision'], last=stamp, arm=dict(updated['arm'], retried=retry))
