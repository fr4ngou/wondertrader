"""HTTP assembly for native strategy operations, backtest tasks and exit admission."""
from asyncio import to_thread
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from .backtest_jobs import (
    TERMINAL,
    BacktestJobs,
    BacktestRequest,
    BacktestState,
    demo_manifest,
    discover,
    strategy_version,
)
from .backtest_shelf import router as shelf_router
from .job_publication import atomic, now, read
from .strategy_manifest import DRAFTS_FILENAME, RunOptions, StrategyDraft
from .run_admission import Admission, problem
from .strategy_control import WEB_RESTART_REQUIRED, OperationRequest, PreviewRequest, StrategyControl
from .strategy_groups import Definition, Groups
from .ui_origin import require_ui_origin, ui_control_allowed


def require_control_write(request):
    try:
        require_ui_origin(request, '运行控制仅接受观衡同源页面')
    except HTTPException as error:
        raise problem(403, 'origin_denied', str(error.detail)) from None
    if request.headers.get('origin') is None or not ui_control_allowed(request):
        raise problem(403, 'loopback_required', '请登录观衡并从同源页面操作，或使用本机页面')


def _automation(groups, stopping):
    while not stopping.wait(3):
        try:
            groups.tick(stopping=stopping)
        except Exception:
            logging.getLogger(__name__).exception("策略调度异常，下一轮重试")


def router(
    settings,
    monitor,
    *,
    runtime_probe=None,
    internal_authorize=None,
    control_root=None,
    runs_root=None,
    config_version=None,
    authenticated=False,
):
    runs_root = runs_root or os.environ.get('GUANHENG_RUNS_ROOT')
    if not control_root and runs_root:
        control_root = Path(runs_root).parent / '.web-control'
    if not control_root and settings.backtest_archive_root:
        control_root = Path(settings.backtest_archive_root) / '.control'
    if not control_root and settings.native_wt_monitor_config:
        control_root = Path(settings.native_wt_monitor_config).parent / '.guanheng-control'
    admission = Admission(control_root)
    jobs = BacktestJobs(settings, admission)
    strategy = StrategyControl(
        settings,
        monitor,
        admission,
        runtime_probe,
        runs_root=runs_root,
        config_version=config_version,
    )

    groups = Groups(strategy)
    jobs.groups = groups

    def recover(stopping):
        while not stopping.is_set():
            try:
                keys = jobs.keys()
            except (OSError, ValueError, HTTPException):
                keys = ()
            for key in keys:
                if stopping.is_set():
                    return
                try:
                    jobs.status(key)
                except (OSError, ValueError, HTTPException, TypeError):
                    continue
            stopping.wait(2)

    @asynccontextmanager
    async def lifecycle(app):
        app.state.strategy_control = strategy
        app.state.backtest_jobs = jobs
        stopping = Event()
        thread = Thread(target=recover, args=(stopping,), daemon=True, name='guanheng-backtest-recovery')
        thread.start()
        scheduler = Thread(target=_automation, args=(groups, stopping), daemon=True, name='guanheng-groups')
        scheduler.start()
        try:
            yield
        finally:
            stopping.set()
            await to_thread(scheduler.join)
            await to_thread(thread.join)

    routes = APIRouter(lifespan=lifecycle)
    ui = APIRouter(prefix='/v1/ui')
    internal = APIRouter(prefix='/internal')

    def authorize_backtest(request):
        if not authenticated:
            require_control_write(request)
            return
        valid = getattr(request.state, 'user_session_valid', None)
        if not callable(valid) or not valid():
            raise problem(401, 'session_required', '请重新登录观衡')

    def choices(mode, controller: StrategyControl | None = None):
        result = []
        active_ctrl = controller or strategy
        for key in discover(jobs.strategy_root):
            try:
                manifest = demo_manifest(jobs.strategy_root, key, mode)
                item = manifest.describe()
            except (OSError, TypeError, KeyError, ValueError):
                continue
            extra: dict = {}
            if mode == 'backtest':
                reason = jobs.availability(key)
            else:
                target_summary, reason = active_ctrl.inspect_static_deployment(manifest)
                if target_summary is not None:
                    extra['deployment_target'] = target_summary
            runtime = 'wtgo' if getattr(manifest, 'runtime', 'python') == 'wtgo' else 'wtpy'
            result.append(dict(item, runtime=runtime, strategy_version=strategy_version(manifest), unavailable=reason, **extra))
        return result

    @ui.get('/backtest-jobs')
    def catalogue():
        return choices('backtest')

    @ui.put('/backtest-jobs/{key}')
    def launch(key: UUID, body: BacktestRequest, request: Request):
        authorize_backtest(request)
        return jobs.start(key, body)

    @ui.get('/backtest-jobs/{key}')
    def status(key: UUID):
        return jobs.status(key, with_progress=True)

    @ui.get('/backtest-tasks')
    def tasks(state: BacktestState | None = None):
        return jobs.tasks(jobs.keys(), state)

    @ui.post('/backtest-tasks/{key}/cancel')
    def cancel(key: UUID, request: Request):
        authorize_backtest(request)
        return jobs.cancel(key)

    @ui.get('/strategy-control/groups')
    def group_definitions(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        if not ui_control_allowed(request):
            raise problem(403, 'local_only', '请登录观衡或使用本机页面')
        require_ui_origin(request, '组合目录仅接受观衡同源请求')
        try:
            return groups.public()
        except (OSError, ValueError, RuntimeError, KeyError):
            raise problem(503, 'monitor_unavailable', '无法核对 WT 监控授权') from None

    def change(group, revision, request, body=None):
        require_control_write(request)
        strategy.session(request)
        try:
            return groups.save(group, revision, body)
        except (OSError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise problem(
                409,
                'invalid_group',
                str(exc) if isinstance(exc, ValueError) else '无法核实组合、清单或调度状态',
            ) from None

    @ui.put('/strategy-control/groups/{group}')
    def save_group(group: str, body: Definition, request: Request):
        return change(group, body.revision, request, body)

    @ui.delete('/strategy-control/groups/{group}')
    def remove_group(group: str, revision: str, request: Request):
        return change(group, revision, request)

    @ui.get('/strategy-control')
    def control_enabled(request: Request, response: Response, group_id: str | None = None):
        response.headers['Cache-Control'] = 'no-store'
        if ui_control_allowed(request):
            require_ui_origin(request, '运行控制仅接受观衡同源页面')
            strategy.session(request, response)
        group = group_id or groups.primary()
        selected = groups.select(group)
        enabled = selected.authorized(group)
        current = selected.current_run(monotonic() + 2)
        try:
            admission.require_open()
            open_for_start = True
        except HTTPException:
            open_for_start = False
        version = selected.version()
        restart_needed = selected.restart_required(version)
        return dict(
            enabled=enabled,
            group_id=group,
            strategies=choices('online', selected),
            preview_supported=True,
            start_enabled=enabled and strategy.runs_root is not None and not restart_needed and open_for_start,
            start_blocker=WEB_RESTART_REQUIRED if restart_needed else None,
            stop_enabled=enabled,
            current_run=current,
        )

    def draft_path():
        if not admission.root:
            raise problem(503, 'control_unconfigured', '请配置运行控制目录')
        return admission.root / DRAFTS_FILENAME

    @ui.get('/strategy-control/drafts')
    def drafts(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        require_ui_origin(request, '策略草稿仅接受观衡同源请求')
        if not ui_control_allowed(request):
            raise problem(403, 'local_only', '请登录观衡或使用本机页面')
        with admission.lock:
            draft_path()
            return groups.drafts()

    @ui.post('/strategy-control/resolve')
    def resolve_draft(body: StrategyDraft, request: Request, mode: Literal['online', 'backtest']):
        require_control_write(request)
        try:
            manifest = demo_manifest(jobs.strategy_root, body.strategy, mode)
        except (ValueError, KeyError, OSError):
            raise problem(409, 'strategy_version_unavailable', '目标模式缺少本机可执行版本') from None
        if manifest.version != body.version:
            raise problem(409, 'strategy_version_unavailable', '本机缺少原策略版本，请安装对应版本')
        try:
            values = manifest.settings(RunOptions(**body.model_dump(include=set(RunOptions.model_fields))))
        except ValueError as exc:
            raise problem(422, 'invalid_parameters', str(exc)) from exc
        if body.group_id:
            row = groups.rows().get(body.group_id)
            if not row or row['revision'] != body.group_revision:
                raise problem(409, 'group_changed', '组定义已变化，请重新选择')
            groups.attach(body.group_id, manifest, values, row=row, overrides=body.overrides)
        elif body.overrides:
            raise problem(422, 'invalid_member', '成员参数需要组合')
        differences = sorted(body.parameters.keys() - values['parameters'].keys())
        saved = {item['name']: item['parameters'] for item in row['definition']['members']} if body.group_id else {}
        for member in values.get('members', []):
            name = member['instance_name']
            supplied = saved.get(name, {}).keys() | body.overrides.get(name, RunOptions()).parameters.keys()
            differences.extend(f'{name}.{key}' for key in sorted(supplied - member['parameters'].keys()))
        return dict(effective=values, differences=differences)

    @ui.put('/strategy-control/drafts')
    def save_draft(body: StrategyDraft, request: Request, mode: Literal['online', 'backtest'] = 'online'):
        require_control_write(request)
        strategy.session(request)
        result = resolve_draft(body, request, mode)
        with admission.lock:
            admission.require_open()
            if body.group_id and groups.rows().get(body.group_id, {}).get('revision') != body.group_revision:
                raise problem(409, 'group_changed', '组定义已变化，请重新选择')
            target = draft_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            saved = groups.drafts()
            saved['group:' + body.group_id if body.group_id else 'strategy:' + body.strategy] = body.model_dump()
            atomic(target, saved)
            return result

    @ui.post('/strategy-control/preview')
    def preview(body: PreviewRequest, request: Request):
        require_control_write(request)
        if not body.strategy and not body.group_id:
            raise problem(404, 'target_required', '请选择启动目标')
        return groups.launch(body, strategy.session(request), preview=True)

    @ui.post('/strategy-control')
    def submit(body: OperationRequest, request: Request):
        require_control_write(request)
        return groups.launch(body, strategy.session(request))

    @ui.get('/strategy-control/operations/{operation_id}')
    def operation(operation_id: UUID):
        return strategy.operation(operation_id)

    def authorize(request):
        if internal_authorize is None:
            raise problem(403, 'service_identity_required', '管理器服务身份未核实')
        result = internal_authorize(request)
        if result is False:
            raise problem(403, 'service_identity_required', '管理器服务身份未核实')

    def activity(request, method=None, identifier=None):
        authorize(request)
        complete = True
        with admission.lock:
            if method == 'PUT':
                drain = admission.set_drain(identifier)
            elif method == 'DELETE':
                drain = admission.clear_drain(identifier)
            else:
                drain = admission.state()
            try:
                keys = jobs.keys()
            except (OSError, ValueError):
                complete, keys = False, ()
        backtests = [row for row in jobs.tasks(keys) if row['state'] not in TERMINAL]
        try:
            deadline = monotonic() + 3
            currents = [controller.current_run(deadline) for controller in groups.all()]
            seen_run_ids = {item.get('run_id') for item in currents if item.get('run_id')}
            for live_cli in strategy.discover_all_live_cli_runs():
                if live_cli['run_id'] not in seen_run_ids:
                    currents.append(live_cli)
                    seen_run_ids.add(live_cli['run_id'])
            with admission.lock:
                operations = strategy.pending()
        except (HTTPException, ValueError, OSError):
            currents, operations, complete = [dict(state='unknown', group_id=None)], [], False
        local_complete = complete and not any(row['state'] == 'unknown' for row in (*operations, *backtests))
        complete = local_complete and all(item['state'] != 'unknown' for item in currents)
        return dict(
            active_strategies=[item for item in currents if item['state'] not in ('stopped', 'unregistered')],
            backtest_tasks=backtests,
            pending_operations=operations,
            complete=complete,
            observed_at=now(),
            active_drain_id=drain.get('active_drain_id'),
            drain_started_at=drain.get('drain_started_at'),
            local_complete=local_complete,
        )

    @internal.get('/activity')
    def activity_manifest(request: Request):
        return activity(request)

    @internal.put('/drain/{identifier}')
    def begin_drain(identifier: UUID, request: Request):
        return activity(request, 'PUT', identifier.hex)

    @internal.delete('/drain/{identifier}')
    def cancel_drain(identifier: UUID, request: Request):
        return activity(request, 'DELETE', identifier.hex)

    ui.include_router(shelf_router(jobs, require_control_write))
    routes.include_router(ui)
    routes.include_router(internal)
    return routes
