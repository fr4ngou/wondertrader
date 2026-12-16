"""Preview, durable idempotent strategy operations and current-run evidence."""
from collections import OrderedDict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import sys
from threading import Lock, Thread
from time import monotonic, sleep, time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from .backtest_jobs import STRATEGY_ID, discover, demo_manifest, strategy_version
from .job_publication import atomic, digest, now, read
from .native_wt_monitor import StartNotSent, registration_snapshot
from .process_evidence import ProcessIdentityChanged, identity
from .run_admission import problem
from .strategy_manifest import RunOptions


SESSION = 'guanheng_control_session'
TERMINAL = {'succeeded', 'failed'}
WEB_RESTART_REQUIRED = 'Web 启动配置已变化，请从观衡启动器重启 Guanheng Server'

GROUP_PATTERN = r'^[A-Za-z0-9_.+@-]{1,64}$'


class PreviewRequest(RunOptions):
    inventory_baseline: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    inventory_quantities: dict[str, dict[str, StrictInt]] = Field(default_factory=dict, max_length=16)
    group_id: str = Field(pattern=GROUP_PATTERN)
    tab_id: UUID
    strategy: str | None = Field(default=None, pattern=STRATEGY_ID)
    version: str | None = Field(default=None, max_length=64)


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    group_id: str = Field(pattern=GROUP_PATTERN)
    action: Literal['start', 'stop']
    operation_id: UUID
    preview_id: UUID | None = None
    tab_id: UUID | None = None
    run_id: UUID | None = None
    force_after: UUID | None = None

    @model_validator(mode='after')
    def action_fields(self):
        if (self.action == 'start' and self.preview_id is not None and self.tab_id is not None
                and self.run_id is None and self.force_after is None):
            return self
        if self.action == 'stop' and self.run_id is not None and self.preview_id is None and self.tab_id is None:
            return self
        raise ValueError('启动须提供预览和标签页编号，停止须提供本次运行编号')


def _timestamp(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    if type(value) in (int, float):
        return float(value)
    raise ValueError('Invalid runtime timestamp')


def _run_identifier(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = UUID(value)
        return value if value in (parsed.hex, str(parsed)) else None
    except ValueError:
        return None


class TargetConflict(ValueError):
    """Process ownership differs from the recorded WatchDog launch."""


class StrategyControl:
    def __init__(self, settings, monitor, admission, preflight, *, runs_root=None, config_version=None):
        self.settings, self.monitor, self.admission = settings, monitor, admission
        self.preflight = preflight
        self.strategy_root = Path(settings.strategy_root)
        self.runs_root = Path(runs_root).resolve() if runs_root else None
        self.config_version = config_version
        self.group_lock = Lock()
        self.memory_lock = Lock()
        self.previews = OrderedDict()
        self.sessions = OrderedDict()
        self.heartbeats = {}
        self.last_current = None
        self.dispatching = set()
        self.groups = None

    def for_group(self, group):
        if self.groups:
            return self.groups.select(group)
        if not self.monitor or self.monitor.bound_group() != group:
            raise problem(403, 'group_denied', '未授权此策略组')
        return self

    def version(self):
        value = self.config_version() if callable(self.config_version) else self.config_version
        if self.config_version is None:
            value = os.environ.get('GUANHENG_CONFIG_VERSION', '')
        try:
            return int(value) if int(value) > 0 else None
        except (ValueError, TypeError):
            return None

    def restart_required(self, version):
        return version is None and callable(self.config_version)

    def authorized(self, group):
        return bool(self.monitor and self.monitor.control_enabled() and self.monitor.bound_group() == group)

    def session(self, request, response=None):
        managed_session = getattr(request.state, 'user_session_id', None)
        if managed_session is not None:
            if not request.state.user_session_valid():
                raise problem(401, 'session_required', '观衡会话已失效，请重新登录')
            return managed_session
        value = request.cookies.get(SESSION)
        with self.memory_lock:
            expired = [key for key, expiry in self.sessions.items() if expiry < monotonic()]
            for key in expired:
                self.sessions.pop(key, None)
            if value in self.sessions:
                return value
            if response is None:
                raise problem(403, 'session_required', '本机控制会话已失效，请重新打开控制页面')
            value = token_urlsafe(32)
            self.sessions[value] = monotonic() + 8 * 3600
            if len(self.sessions) > 256:
                self.sessions.popitem(last=False)
        response.set_cookie(SESSION, value, max_age=8 * 3600, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https', path='/v1/ui/strategy-control')
        return value

    def _operation_path(self, identifier):
        if self.admission.root is None:
            raise problem(503, 'control_unconfigured', '未配置启停操作记录目录')
        return self.admission.root/'operations'/(UUID(identifier).hex + '.json')

    def records(self):
        if self.admission.root is None:
            return []
        try:
            with self.admission.lock:
                return [read(path) for path in (self.admission.root/'operations').glob('*.json')]
        except (OSError, ValueError) as error:
            raise problem(503, 'operations_unverified', '无法核实已受理启停操作') from error

    @staticmethod
    def public(value):
        return {key: value[key] for key in ('operation_id', 'action', 'group_id', 'run_id', 'state',
                                            'message', 'accepted_at', 'updated_at', 'stop_timeout') if key in value}

    def _record(self, value, **updates):
        result = dict(value, updated_at=now())
        result.update(updates)
        target = self._operation_path(value['operation_id'])
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic(target, result)
        return result

    def _registration(self, deadline):
        if self.monitor is None:
            return dict(group_id=None, registered=False, running=False)
        return self.monitor.registration(deadline)

    def _runtime(self, identifier, registration):
        if self.runs_root is None:
            return None, False, False
        path = self.runs_root/identifier/'status.json'
        if path.resolve() != path:
            raise ValueError('Runtime status path changed')
        with self.memory_lock:
            previous = self.heartbeats.get(identifier)
        marker_path = path.with_name('process.json')
        if marker_path.resolve() != marker_path:
            raise TargetConflict('Process evidence path changed')
        marker = read(marker_path)
        if marker is not None and marker.get('run_id') != identifier:
            raise TargetConflict('Process evidence belongs to another run')
        try:
            report = read(path)
            if report is not None and report.get('run_id') != identifier:
                raise TargetConflict('Runtime run id changed')
        except TargetConflict:
            raise
        except (OSError, ValueError):
            if previous is None and marker is None:
                raise
            report = None
        evidence = [item for item in (marker, report) if item is not None]
        witnesses = [(item['pid'], item['process_created']) for item in evidence]
        if previous:
            witnesses.append(previous[2])
        if not witnesses:
            # WatchDog can restart before the first heartbeat. Its negative
            # running flag alone cannot prove that a dispatched process exited.
            if registration.get('pid') or (registration.get('snapshot', {}).get('digest')
                                           and not registration.get('not_dispatched')):
                return None, None, False
            return None, False, False
        pid, created = witnesses[0]
        if type(pid) is not int or not 0 < pid < 2**31 or not isinstance(created, str) or not created:
            raise TargetConflict('Invalid runtime identity')
        if any(witness != witnesses[0] for witness in witnesses):
            raise TargetConflict('Process and heartbeat disagree')
        if registration.get('pid') not in (None, 0, pid):
            raise TargetConflict('WatchDog and strategy process disagree')
        try:
            matches = identity(pid, expected_created=created, raise_on_mismatch=True) is not None
        except ProcessIdentityChanged as exc:
            if registration.get('running') is not False:
                raise TargetConflict('Runtime process identity has changed') from exc
            matches = False
        if registration.get('running') is False and not matches:
            return None, False, False
        if report is None:
            if previous:
                raise ValueError('Unreadable heartbeat')
            return None, matches, False
        sequence = report['sequence']
        heartbeat = _timestamp(report['heartbeat_at'])
        if type(sequence) is not int or sequence < 0 or not time() - 365 * 86400 <= heartbeat <= time() + 5:
            raise ValueError('Invalid runtime evidence')
        with self.memory_lock:
            previous = self.heartbeats.get(identifier)
            if previous and (pid, created) != previous[2]:
                raise TargetConflict('Runtime process incarnation changed')
            if previous and sequence < previous[0]:
                raise ValueError('Runtime sequence or process incarnation changed')
            observed = previous[1] if previous and previous[0] == sequence else monotonic() - max(0, time()-heartbeat)
            self.heartbeats = {identifier: (sequence, observed, (pid, report['process_created']))}
        summary = {key: report[key] for key in ('runtime_state', 'execution_mode', 'initialization', 'market',
                                                'decision', 'trade_channel', 'trade_channel_reason',
                                                'last_market_at', 'last_decision_at',
                                                'heartbeat_at', 'sequence') if key in report}
        return summary, matches, monotonic() - observed < 15

    def current_run(self, deadline, *, reconcile=True):
        current = dict(group_id=self.monitor.bound_group() if self.monitor else None, run_id=None,
                       state='unknown', observed_at=None, strategy_id=None, strategy_version=None)
        try:
            registration = self._registration(deadline)
            current['group_id'] = registration['group_id']
            current['observed_at'] = now()
            snapshot = registration.get('snapshot')
            running = registration['running']
            if not registration['registered']:
                current['state'] = 'unregistered'
            elif snapshot is not None:
                settings = snapshot['settings']
                identifier = _run_identifier(snapshot.get('run_id'))
                current.update(run_id=identifier, strategy_id=settings.get('strategy'),
                               strategy_version=snapshot.get('strategy_version'), settings=settings)
                if identifier is not None:
                    try:
                        if 'digest' in snapshot:
                            recorded = [row for row in self.records() if row and row['action'] == 'start'
                                        and row['group_id'] == current['group_id'] and row['run_id'] == identifier]
                            if len(recorded) != 1 or recorded[0].get('registration_digest') != snapshot['digest']:
                                raise TargetConflict('WatchDog registration differs from the accepted run')
                        report, alive, fresh = self._runtime(identifier, registration)
                    except TargetConflict:
                        current['target_conflict'] = True
                        raise
                    if running is False and alive is False:
                        current['state'] = 'stopped'
                    elif running is True and report is None:
                        current['state'] = 'awaiting_report'
                    elif running is True and alive and fresh:
                        current.update(state='running', report=report)
                    elif report is not None:
                        current['last_report_at'] = report.get('heartbeat_at')
                elif running is False:
                    # Legacy owned registration can supply parameters for a new, uniquely named run.
                    current['state'] = 'stopped'
            elif running is True:
                current['state'] = 'awaiting_report'
            with self.memory_lock:
                self.last_current = dict(current)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError):
            with self.memory_lock:
                if self.last_current and current['observed_at'] is None:
                    current.update(self.last_current, observed_at=None)
            current['state'] = 'unknown'
        if reconcile:
            with self.admission.lock:
                operations = self._reconcile_operations(current)
            active = next((row for row in operations if row['group_id'] == current['group_id'] and row['state'] in ('accepted', 'running')), None)
            if active and current['state'] in ('unregistered', 'stopped', 'awaiting_report', 'running'):
                current['state'] = 'starting' if active['action'] == 'start' else 'stopping'
                current['run_id'] = active['run_id']
        return current

    def _reconcile_operations(self, current):
        pending = []
        records = self.records()
        stops = {(r['group_id'], r['run_id']) for r in records if r and r['action'] == 'stop'
                 and r['state'] != 'failed' and r.get('submitted')}
        for operation in records:
            if operation is None or operation['state'] in TERMINAL:
                continue
            if operation['group_id'] == current['group_id']:
                exact = current['run_id'] == operation['run_id']
                target = current['state']
                if exact and ((operation.get('submitted') and operation['action'] == 'start' and target in (
                        'running', 'awaiting_report')) or (operation['action'] == 'stop' and target == 'stopped')):
                    self._record(operation, state='succeeded', message=None)
                    continue
                if operation['operation_id'] not in self.dispatching:
                    if (exact and target == 'stopped' and operation['action'] == 'start'
                            and (operation.get('acknowledged') or (operation['group_id'], operation['run_id']) in stops)):
                        self._record(operation, state='failed', message='未确认启动成功，策略进程已退出')
                        continue
                    if operation['action'] == 'stop' and target != 'unknown' and not exact:
                        self._record(operation, state='failed', message='目标运行已切换，旧操作不再作用于当前进程')
                        continue
                    if not operation.get('submitted'):
                        self._record(operation, state='failed', message='Web 重启前尚未向 WatchDog 发出操作')
                        continue
                    if operation.get('submitted') and operation['state'] != 'unknown':
                        operation = self._record(operation, state='unknown', message='等待核实 WatchDog 执行结果')
            pending.append(operation)
        return pending

    def pending(self):
        return [self.public(row) for row in self.records() if row is not None and row['state'] not in TERMINAL]

    def _resolve(self, body, registration):
        available = registration.get('settings', {})
        selected = body.strategy or available.get('strategy')
        if selected not in discover(self.strategy_root):
            raise problem(409, 'strategy_required', '请选择已登记的可执行策略')
        try:
            manifest = demo_manifest(self.strategy_root, selected, 'online')
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise problem(409, 'strategy_unavailable', '当前策略版本缺少可执行的在线入口') from error
        version = strategy_version(manifest)
        requested_version = body.version or (registration.get('strategy_version') if body.strategy is None else None)
        if requested_version is not None and requested_version != version:
            raise problem(409, 'strategy_version_unavailable', '请求的策略版本当前不可执行', field='version')
        overrides = body
        if body.strategy is None:
            overrides = RunOptions(instruments=available.get('instruments') if body.instruments is None else body.instruments,
                                   benchmarks=available.get('benchmarks') if body.benchmarks is None else body.benchmarks,
                                   parameters=dict(available.get('parameters', {}), **body.parameters))
        try:
            values = manifest.settings(overrides)
        except ValueError as error:
            raise problem(422, 'invalid_parameters', str(error), field='parameters') from error
        if self.groups:
            self.groups.attach(body.group_id, manifest, values)
        return manifest, version, values

    def _python(self):
        python = self.settings.online_python or sys.executable
        if not Path(python).is_absolute() or not Path(python).is_file() or not os.access(python, os.X_OK):
            raise ValueError('在线策略解释器无效，请检查 online_python')
        return python

    def preview(self, body, session):
        if not self.authorized(body.group_id):
            raise problem(403, 'strategy_control_denied', '此实例未授权该组合启停')
        with self.admission.lock:
            self.admission.require_open()
        current = self.current_run(monotonic() + 3)
        manifest, version, values = self._resolve(body, current)
        claim = dict(group_id=body.group_id, strategy_id=manifest.data['id'], strategy_version=version,
                     config_version=self.version(), parameters_digest=digest(values))
        if values["strategy"] == "dual_thrust_etf":
            rows = [values, *values.get("members", [])]
            if any(row["parameters"].get("initial_cash") for row in rows):
                if any(not row["parameters"].get("initial_cash") for row in rows):
                    raise problem(422, "missing_amount", "启用分账时每位成员都须填写初始资金")
                if len({(tuple(r["instruments"]), r["parameters"]["period"]) for r in rows}) != 1:
                    raise problem(422, "invalid_batch", "本地仿真分账示例要求成员使用相同标的与周期")
                scope = values.get("portfolio_uid", body.group_id)
                claim["allocation"] = [[scope + "/" + row.get("instance_name", values["strategy"]),
                                        str(row["parameters"]["initial_cash"])] for row in rows]
        if values["strategy"] == "resonance_v1" and values["parameters"].get("use_allocation"):
            scope = values.get("portfolio_uid", body.group_id)
            claim["allocation"] = [[scope + "/resonance_v1", str(values["parameters"]["capital"])]]
        if "allocation" in claim:
            claim["inventory"] = dict(instruments=values["instruments"], baseline=body.inventory_baseline,
                                      quantities=body.inventory_quantities)
        elif body.inventory_quantities or body.inventory_baseline:
            raise problem(422, "invalid_inventory", "接管持仓需要启用分账")
        blockers = []
        if current['state'] not in ('unregistered', 'stopped'):
            blockers.append('当前策略组状态须确认为未登记或已停止')
        if not (manifest.folder/'online.local.json').is_file():
            blockers.append('请先配置本机 online.local.json')
        try:
            self._python()
        except ValueError as error:
            blockers.append(str(error))
        manager = {}
        if self.restart_required(claim['config_version']):
            blockers.append(WEB_RESTART_REQUIRED)
        elif self.preflight is None or self.runs_root is None or claim['config_version'] is None:
            blockers.append('管理器受管预检尚未配置')
        else:
            try:
                manager = self.preflight(claim, monotonic() + 4)
                expires = float(manager['expires_at'])
                if not isinstance(manager['preflight_id'], str) or not (time() - 1 < expires < time() + 300):
                    raise ValueError('Invalid manager preflight evidence')
                reasons = manager.get('blocking_reasons', [])
                if not isinstance(reasons, list) or not all(isinstance(item, str) for item in reasons):
                    raise ValueError('Invalid manager preflight blockers')
                blockers.extend(reasons)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, HTTPException) as error:
                manager = {}
                blockers.append(self._preflight_error(error))
        identifier = uuid4().hex
        lifetime = min(60, max(0, float(manager['expires_at'])-time())) if manager else 60
        previous = current.get('settings', {}).get('parameters', {}) if current.get('strategy_id') == manifest.data['id'] else {}
        if not previous:
            previous = manifest.settings(RunOptions())['parameters']
        differences = {key: dict(previous=previous.get(key), value=value) for key, value in values['parameters'].items()
                       if previous.get(key) != value}
        target = manager.get('target') or {}
        if not isinstance(target, dict):
            target = {}
        target = {key: target[key] for key in ('role', 'source_id', 'binding_id', 'active_trade_route', 'account_environment', 'view_relation')
                  if isinstance(target.get(key), str)}
        summary = dict(preview_id=identifier, group_id=body.group_id, version=version,
                       configuration_version=claim['config_version'], parameters_digest=claim['parameters_digest'],
                       expires_at=datetime.fromtimestamp(time()+lifetime, timezone.utc).isoformat(), blockers=blockers,
                       parameter_differences=differences,
                       preflight=dict(target=target, execution_mode=manager.get('execution_mode')), **values)
        if "allocation" in claim:
            summary["allocation"] = manager.get("allocation")
            if session == "scheduler" and (summary["allocation"] or {}).get("baseline"):
                blockers.append("请手动确认首次分账")
            if not summary["allocation"] or manager.get("execution_mode") != "local_paper":
                blockers.append("分账仅支持已核实资金的本地仿真执行")
        with self.memory_lock:
            while self.previews and next(iter(self.previews.values()))['expires'] < monotonic():
                self.previews.popitem(last=False)
            if len(self.previews) >= 256:
                self.previews.popitem(last=False)
            self.previews[identifier] = dict(session=session, tab_id=body.tab_id, body=body, claim=claim,
                                             summary=summary, expires=monotonic() + lifetime,
                                             pin=manager.get('automation_pin'), manager_id=manager.get('preflight_id'))
        return summary

    @staticmethod
    def _preflight_error(error):
        if isinstance(error, HTTPException):
            detail = error.detail
            if isinstance(detail, dict):
                detail = detail.get('message')
            if isinstance(detail, str) and detail:
                return detail
        return '管理器预检暂不可用，请重新预览'

    def submit(self, body, session, *, automatic=False):
        key = body.operation_id.hex
        path = self._operation_path(key)
        request_data = body.model_dump(mode='json')
        if not self.authorized(body.group_id):
            raise problem(403, 'strategy_control_denied', '此实例未授权该组合启停')
        with self.admission.lock:
            previous = read(path)
            if previous:
                if request_data != previous['request']:
                    raise problem(409, 'operation_key_conflict', '操作编号已用于其他请求')
                return self.public(previous)
            existing = [row for row in self.pending() if row['group_id'] == body.group_id]
            if body.action == 'start':
                self.admission.require_open()
                version = self.version()
                if self.restart_required(version):
                    raise problem(409, 'web_restart_required', WEB_RESTART_REQUIRED)
                if existing:
                    raise problem(409, 'operation_pending', '策略组仍有未决操作')
                with self.memory_lock:
                    preview = self.previews.get(body.preview_id.hex)
                    if (preview is None or preview['expires'] <= monotonic() or preview['session'] != session
                            or preview['tab_id'] != body.tab_id or preview['claim']['group_id'] != body.group_id
                            or preview['claim']['config_version'] != version or preview['summary']['blockers']):
                        raise problem(409, 'preview_invalid', '预览已过期、被使用或无法确认，请重新预览')
                    self.previews.pop(body.preview_id.hex)
                run = uuid4().hex
            else:
                if any(row['action'] == 'stop' and row['state'] in ('accepted', 'running') for row in existing):
                    raise problem(409, 'operation_pending', '同组停止操作仍待核实')
                preview, run = None, body.run_id.hex
                if body.force_after and not any(
                        row['operation_id'] == body.force_after.hex and row['action'] == 'stop'
                        and row['run_id'] == run and row.get('stop_timeout') for row in existing):
                    raise problem(409, 'stop_not_timed_out', '本次运行没有对应的超时停止请求')
            if self.groups:
                self.groups.submitted(body, preview, run, automatic)
            item = self._record(dict(operation_id=key, group_id=body.group_id, action=body.action, run_id=run,
                                     state='accepted', request=request_data, accepted_at=now(), submitted=False,
                                     execution_mode=preview['summary']['preflight']['execution_mode'] if preview else None))
            self.dispatching.add(key)
        # Graceful Server shutdown must allow an accepted WatchDog request to finish recording its outcome.
        Thread(target=self._execute, args=(item, preview), daemon=False).start()
        return self.public(item)

    def _execute(self, item, preview):
        try:
            with self.group_lock:
                with self.admission.lock:
                    item = self._record(item, state='running')
                deadline = monotonic() + 10
                if item['action'] == 'start':
                    self._start(item, preview, deadline)
                else:
                    self._stop(item, deadline)
                current = self.current_run(deadline, reconcile=False)
                with self.admission.lock:
                    self.dispatching.discard(item['operation_id'])
                    self._reconcile_operations(current)
        except (OSError, ValueError, KeyError, LookupError, RuntimeError, HTTPException, TypeError) as error:
            with self.admission.lock:
                item = read(self._operation_path(item['operation_id'])) or item
                if item['state'] not in TERMINAL:
                    sent = bool(item.get('submitted')) and not isinstance(error, StartNotSent)
                    self._record(item, state='unknown' if sent else 'failed', submitted=sent,
                                 message=self._operation_error(error, sent))
        finally:
            with self.admission.lock:
                self.dispatching.discard(item['operation_id'])

    @staticmethod
    def _operation_error(error, submitted):
        if isinstance(error, HTTPException):
            return StrategyControl._preflight_error(error)
        if submitted:
            return 'WatchDog 执行结果待核实，请按操作编号查询'
        if isinstance(error, StartNotSent):
            return str(error)
        if isinstance(error, LookupError) and str(error):
            return str(error)
        return '未能核实策略状态或受管预检，请重新核对'

    def _start(self, item, preview, deadline):
        current = self.current_run(deadline, reconcile=False)
        if current['state'] not in ('unregistered', 'stopped'):
            raise LookupError('策略组当前状态尚未核实为已停止')
        if preview['expires'] <= monotonic():
            raise LookupError('预览已过期，请重新预览')
        manifest, version, values = self._resolve(preview['body'], current)
        claim = preview['claim']
        if claim['config_version'] != self.version() or version != claim['strategy_version'] or digest(values) != claim['parameters_digest']:
            raise LookupError('策略配置或参数已变化，请重新预览')
        python = self._python()
        response = self.preflight(dict(claim, preflight_id=preview['manager_id'], operation_id=item['operation_id'],
                                       run_id=item['run_id']), deadline)
        if (response['run_id'] != item['run_id'] or response['descriptor_ref'] != f"{item['run_id']}/expected.json"
                or not re.fullmatch(r'[a-f0-9]{64}', response['descriptor_digest'])):
            raise LookupError('管理器的本次运行描述未核实')
        recovery = response.get('recovery_id')
        if not isinstance(recovery, str) or not re.fullmatch('[0-9a-f]{64}', recovery):
            raise LookupError('本次运行的恢复标识未核实')
        runtime = self.runs_root.parent / 'strategy-runtime'
        if values.get('portfolio_id'):
            runtime = runtime / 'groups' / values['portfolio_uid']
        runtime = runtime / values['strategy'] / recovery
        if runtime.resolve() != runtime:
            raise LookupError('本次运行的恢复目录发生变化')
        values = dict(values, runtime_dir=str(runtime), run_id=item['run_id'], strategy_version=version, config_version=claim['config_version'],
                      parameters_digest=claim['parameters_digest'], descriptor_ref=response['descriptor_ref'],
                      descriptor_digest=response['descriptor_digest'], runs_root=str(self.runs_root))
        _, registration_digest = registration_snapshot(item['group_id'], values)
        with self.admission.lock:
            if claim['config_version'] != self.version():
                raise LookupError('策略配置已变化，请重新预览')
            self._record(item, submitted=True, descriptor_ref=values['descriptor_ref'],
                         registration_digest=registration_digest,
                         descriptor_digest=values['descriptor_digest'], parameters_digest=values['parameters_digest'])
        self.monitor.start_selected(deadline, item['group_id'], manifest, values, python)
        with self.admission.lock:
            saved = read(self._operation_path(item['operation_id']))
            if saved['state'] not in TERMINAL:
                self._record(saved, acknowledged=True)

    def _stop(self, item, deadline):
        current = self.current_run(deadline, reconcile=False)
        run = item['run_id']
        if current['run_id'] != run or current['group_id'] != item['group_id'] or current.get('target_conflict'):
            raise LookupError('目标运行无法核实或已切换，未发出停止请求，请刷新后重试')
        # A lost WatchDog connection must not turn cached registration into kill authority.
        # A run-scoped stop file is safe even for an orphan after a monitor restart.
        folder = self.runs_root / run if self.runs_root else None
        if folder and folder.resolve() != folder:
            raise LookupError('运行目录已变化，请核实目标')
        if not folder or not folder.is_dir():
            raise LookupError('无法核实本次运行目录，未发出停止请求')
        forced = (item.get('request') or {}).get('force_after')
        if forced:
            request = read(folder/'stop-request.json')
            if request != dict(run_id=run, operation_id=UUID(forced).hex):
                raise LookupError('超时停止请求已变更，请重新核实')
        elif current['state'] != 'stopped':
            atomic(folder/'stop-request.json', dict(run_id=run, operation_id=item['operation_id']))
        with self.admission.lock:
            self._record(item, submitted=True)
        if current['state'] == 'stopped':
            return
        if not forced:
            until = min(deadline - 2, monotonic() + 3)
            while monotonic() < until:
                try:
                    report = read(folder/'status.json') or {}
                    if (report.get('run_id') == run and report.get('stop_ready') is True
                            and report.get('stop_operation_id') == item['operation_id']):
                        break
                except (OSError, ValueError):
                    pass
                sleep(.05)
            else:
                with self.admission.lock:
                    self._record(item, submitted=True, state='unknown', stop_timeout=True,
                                 message='停止超时，等待策略清理。未强制结束，请核实进程及在挂委托。')
                return
        verified = self.current_run(deadline, reconcile=False)
        if (verified.get('observed_at') is None or verified.get('target_conflict')
                or verified['run_id'] != run or verified['group_id'] != item['group_id']):
            raise LookupError('无法复核正在停止的运行')
        if verified['state'] == 'stopped':
            return
        witness = read(folder/'process.json') or read(folder/'status.json') or {}
        pid = witness.get('pid')
        if (witness.get('run_id') != run or type(pid) is not int or pid <= 0
                or not witness.get('process_created')
                or identity(pid, expected_created=witness['process_created']) is None):
            raise LookupError('策略进程身份未通过复核')
        accepted = next((r for r in self.records() if r and r['action'] == 'start'
                         and r['run_id'] == run and r['group_id'] == item['group_id']), None)
        self.monitor.control(deadline, item['group_id'], 'stop', expected_run=run,
                             expected_digest=accepted.get('registration_digest') if accepted else None)

    def operation(self, operation_id):
        key = self._operation_path(operation_id.hex)
        # Windows 不允许读句柄与同一文件的原子替换重叠。只在本地读写时持锁。
        with self.admission.lock:
            result = read(key)
        if result is None:
            raise problem(404, 'operation_not_found', '未找到启停操作')
        if result['state'] not in TERMINAL:
            controller = self.groups.select(result['group_id']) if self.groups else self
            controller.current_run(monotonic() + 2)
            with self.admission.lock:
                result = read(key)
        return self.public(result)
