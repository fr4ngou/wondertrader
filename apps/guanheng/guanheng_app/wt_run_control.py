"""HTTP assembly for native strategy operations, backtest tasks and exit admission."""
from asyncio import to_thread
from contextlib import asynccontextmanager
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from .backtest_jobs import BacktestJobs, BacktestRequest, BacktestState, discover, TERMINAL, demo_manifest, strategy_version
from .backtest_shelf import router as shelf_router
from .job_publication import now
from .run_admission import Admission, problem
from .strategy_control import OperationRequest, PreviewRequest, StrategyControl, WEB_RESTART_REQUIRED
from .strategy_groups import Definition, Groups
from .ui_origin import require_ui_origin


def is_local(request):
    return (request.client is not None and request.client.host in ('127.0.0.1', '::1')
            and request.url.hostname in ('localhost', '127.0.0.1', '::1'))


def local_write(request):
    try:
        require_ui_origin(request, '运行控制仅接受本机同源页面')
    except HTTPException as error:
        raise problem(403, 'origin_denied', str(error.detail)) from None
    if not is_local(request) or request.headers.get('origin') is None:
        raise problem(403, 'loopback_required', '请在观衡所在机器的本机页面操作')


def router(settings, monitor, *, preflight=None, internal_authorize=None, control_root=None,
           runs_root=None, config_version=None, authenticated=False):
    runs_root = runs_root or os.environ.get('GUANHENG_RUNS_ROOT')
    if not control_root and runs_root:
        control_root = Path(runs_root).parent/'.web-control'
    if not control_root and settings.backtest_archive_root:
        control_root = Path(settings.backtest_archive_root)/'.control'
    if not control_root and settings.native_wt_monitor_config:
        control_root = Path(settings.native_wt_monitor_config).parent/'.guanheng-control'
    admission = Admission(control_root)
    jobs = BacktestJobs(settings, admission)
    strategy = StrategyControl(settings, monitor, admission, preflight,
                               runs_root=runs_root, config_version=config_version)

    groups = Groups(strategy)

    def automation(stopping):
        while not stopping.wait(3):
            try:
                groups.tick(stopping=stopping)
            except (OSError, ValueError, HTTPException):
                continue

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
        scheduler = Thread(target=automation, args=(stopping,), daemon=True, name='guanheng-groups')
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
            local_write(request)
            return
        # The managed server's access middleware owns the session, Origin and CSRF checks.
        valid = getattr(request.state, 'user_session_valid', None)
        if not callable(valid) or not valid():
            raise problem(401, 'session_required', '请重新登录观衡')

    def choices(mode):
        result = []
        for key in discover(jobs.strategy_root):
            try:
                manifest = demo_manifest(jobs.strategy_root, key, mode)
                item = manifest.describe()
            except (OSError, TypeError, KeyError, ValueError):
                continue
            reason = jobs.availability(key) if mode == 'backtest' else None
            if mode == 'online' and not (manifest.folder/'online.local.json').is_file():
                reason = '请先配置本机 online.local.json'
            result.append(dict(item, strategy_version=strategy_version(manifest), unavailable=reason))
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
        if not is_local(request):
            raise problem(403, 'local_only', '仅限本机操作')
        require_ui_origin(request, '仅限本机同源操作')
        try:
            return groups.public()
        except (OSError, ValueError, RuntimeError, KeyError):
            raise problem(503, 'monitor_unavailable', '无法核对 WT 监控授权') from None

    def change(group, revision, request, body=None):
        local_write(request)
        strategy.session(request)
        try:
            return groups.save(group, revision, body)
        except (OSError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise problem(409, 'invalid_group', str(exc) if isinstance(exc, ValueError)
                          else '无法核实组合、清单或调度状态') from None

    @ui.put('/strategy-control/groups/{group}')
    def save_group(group: str, body: Definition, request: Request):
        return change(group, body.revision, request, body)

    @ui.delete('/strategy-control/groups/{group}')
    def remove_group(group: str, revision: str, request: Request):
        return change(group, revision, request)

    @ui.get('/strategy-control')
    def control_enabled(request: Request, response: Response, group_id: str | None = None):
        response.headers['Cache-Control'] = 'no-store'
        if is_local(request):
            require_ui_origin(request, '运行控制仅接受本机同源页面')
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
        return dict(enabled=enabled, group_id=group, strategies=choices('online'),
                    start_enabled=enabled and preflight is not None and strategy.runs_root is not None
                    and version is not None and open_for_start,
                    start_blocker=WEB_RESTART_REQUIRED if selected.restart_required(version) else None,
                    stop_enabled=enabled, current_run=current)

    @ui.post('/strategy-control/preview')
    def preview(body: PreviewRequest, request: Request, response: Response):
        local_write(request)
        response.headers['Cache-Control'] = 'no-store'
        return groups.select(body.group_id).preview(body, strategy.session(request, response))

    @ui.post('/strategy-control')
    def submit(body: OperationRequest, request: Request):
        local_write(request)
        return groups.select(body.group_id).submit(body, strategy.session(request))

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
            with admission.lock:
                operations = strategy.pending()
        except (HTTPException, ValueError, OSError):
            currents, operations, complete = [dict(state='unknown', group_id=None)], [], False
        local_complete = complete and not any(row['state'] == 'unknown' for row in (*operations, *backtests))
        complete = local_complete and all(item['state'] != 'unknown' for item in currents)
        return dict(active_strategies=[item for item in currents if item['state'] not in ('stopped', 'unregistered')],
                    backtest_tasks=backtests, pending_operations=operations, complete=complete,
                    observed_at=now(), active_drain_id=drain.get('active_drain_id'),
                    drain_started_at=drain.get('drain_started_at'), local_complete=local_complete)

    @internal.get('/activity')
    def activity_manifest(request: Request):
        return activity(request)

    @internal.put('/drain/{identifier}')
    def begin_drain(identifier: UUID, request: Request):
        return activity(request, 'PUT', identifier.hex)

    @internal.delete('/drain/{identifier}')
    def cancel_drain(identifier: UUID, request: Request):
        return activity(request, 'DELETE', identifier.hex)

    ui.include_router(shelf_router(jobs, local_write))
    routes.include_router(ui)
    routes.include_router(internal)
    return routes
