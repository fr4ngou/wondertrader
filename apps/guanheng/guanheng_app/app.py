"""观衡只读HTTP入口；WT运行生命周期独立，个人观察偏好由本应用拥有。"""
import asyncio
import mimetypes
import os
from . import manager_bridge, workspace_routes
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from time import monotonic

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .contracts.market import MAX_MINUTE_TRADING_DAYS, MarketChartBenchmark, MarketChartBenchmarkPoint, MarketChartBundle
from .native_chart import build_native_chart, normalize_chart_symbol, unavailable_native_chart
from .reading import BoundedReader, ReadCapacityError
from .settings import ConsoleSettings
from .watchlist import WatchlistOwner, WatchlistError, UNAVAILABLE, UNCONFIGURED
from .watchlist_routes import router as watchlist_router, watchlist_error, REQUEST_SECONDS
from .contracts.watchlist import MAX_ITEMS as WATCHLIST_MAX_ITEMS
from .contracts import MAX_VERSIONS as CONFIGURATION_MAX_VERSIONS
from .runtime_status_routes import router as status_router
from .wt_runtime_observation import router as wt_runtime_router
from .wt_business_observation import router as wt_business_router
from .qmt_account_observation import REQUEST_SECONDS as QMT_ACCOUNT_REQUEST_SECONDS
from .backtest_readonly import router as backtest_router, REQUEST_SECONDS as BACKTEST_REQUEST_SECONDS
from .strategy_catalog import strategy_catalog
from .wt_run_control import router as run_control_router
from .native_wt_monitor import NativeWtMonitor
from .wt_group_filters import install_filters
from .wt_monitor_feed import install_feed
from .wt_monitor_panels import MonitorPanels, PANELS
from .observation.contracts import ObservationError
from .observation.runtime import build_prepared_reader as observation_reader
from .observation.routes import make_router as observation_router, observation_error, REQUEST_SECONDS as OBSERVATION_REQUEST_SECONDS
from .security_catalog import SecurityCatalog
from .security_routes import router as security_router
from .live_strategy_performance import LiveStrategyPerformanceOwner
from .live_strategy_routes import router as live_strategy_router
from .ui_origin import LoopbackHostMiddleware, require_ui_origin, ui_control_allowed
from .strategy_target_history_routes import router as strategy_target_history_router

UNMIGRATED_REASON = "该观衡只读功能正在接入WonderTrader公开结果"
LIVE_OBSERVATION_SECONDS = 30  # App本地观察节拍；不触发交易或来源查询。


async def _initialize_document(reader, owner):
    """个人自选沿原读池初始化；在途文件操作由自选owner持续持有。"""
    deadline = monotonic() + REQUEST_SECONDS
    future = None
    try:
        future = reader.submit(lambda _remaining: owner.start(deadline), deadline)
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.wait_for(asyncio.shield(wrapped), max(0, deadline-monotonic()))
    except (ReadCapacityError, TimeoutError):
        pass
    finally:
        if future is not None:
            future.cancel()


async def _live_observation_call(application, operation, seconds):
    """线上观察复用原读池及绝对截止；取消后在途IO仍由该读池负责回收。"""
    deadline = monotonic() + seconds
    future = None
    try:
        future = application.state.reader.submit(lambda _remaining: operation(deadline), deadline)
        wrapped = asyncio.wrap_future(future)
        wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.wait_for(asyncio.shield(wrapped), max(0, deadline-monotonic()))
    except Exception as error:
        # 单轮观察失败保留原副本；HTTP读取继续表达真实可用性，不阻断其它页面。
        application.state.live_observation_error = type(error).__name__
    else:
        application.state.live_observation_error = None
    finally:
        if future is not None:
            future.cancel()


async def _capture_live_observations(application):
    """App在线时每30秒观察原发布；不依赖浏览器页面，也不创建交易或来源角色。"""
    while True:
        await asyncio.sleep(LIVE_OBSERVATION_SECONDS)
        await _live_observation_call(application, application.state.live_strategy_performance.capture_current, 2)


def create_app(settings=None, market_client_factory=None, static_directory=None, watchlist_owner_factory=None, *,
               management=None, runtime_probe=None, strategy_config_version=None, deployment_status=None,
               authentication=None, access_middleware=None, account_equity_file=None):
    """构造只读消费者；生命周期只拥有Web读池、个人自选和独立观察读取。"""
    configured = settings if settings is not None else ConsoleSettings.load()
    market_timeout = (
        max(configured.wondertrader_market_timeout_seconds, 15.0)
        if configured.uses_qmt_market and configured.wondertrader_market_timeout_seconds == 2.0
        else configured.wondertrader_market_timeout_seconds
    )
    securities = SecurityCatalog(configured.security_catalog_file)
    native_monitor = NativeWtMonitor(configured.native_wt_monitor_config) if configured.native_wt_monitor_config else None

    @asynccontextmanager
    async def lifespan(application):
        application.state.qmt_market = None
        application.state.qmt_account = None
        application.state.reader = BoundedReader()
        # 柜台直查、行情和运行状态分别限流，状态请求一次最多并发五项。
        application.state.account_reader = BoundedReader(name="account")
        application.state.market_reader = BoundedReader(workers=3, capacity=32, name="market")
        application.state.status_reader = BoundedReader(workers=5, capacity=10, name="status")
        # 切换报告时，原两项读取可能仍在收尾；为新绩效和记录各留等待位。
        # 继续单线程读取原件，避免与行情/账户共用读取线程。
        application.state.backtest_reader = BoundedReader(workers=1, capacity=4)
        from .strategy_position_quotes import PositionQuoteOwner
        application.state.position_quotes = PositionQuoteOwner(configured,market_client_factory)
        application.state.watchlist_owner = None
        application.state.observation_owner = None
        application.state.observation_error = None
        application.state.live_strategy_performance = LiveStrategyPerformanceOwner(
            configured, history_root=configured.live_strategy_history_root, watchlist_root=configured.watchlist_root)
        application.state.live_observation_task = None
        application.state.live_observation_error = None
        application.state.shutdown_complete = False
        application.state.shutdown_errors = ()
        lifecycle_error = None
        readers = (application.state.reader, application.state.account_reader,
                   application.state.market_reader, application.state.status_reader)
        try:
            for reader in readers:
                reader.start()
            application.state.backtest_reader.start()
            application.state.position_quotes.start()
            if configured.uses_qmt_market and configured.qmt_market_client_config:
                from .qmt_market import QmtMarket
                try:
                    application.state.qmt_market = QmtMarket(
                        configured.qmt_market_pair_dir, configured.qmt_market_client_config,
                        stubs=configured.qmt_client_stubs, capabilities=configured.qmt_market_capabilities_file)
                except (OSError, ImportError, KeyError, TypeError, ValueError, RuntimeError):
                    # 行情连接初始化失败时，策略状态和回测继续可用。
                    pass
            if (configured.account_source == "qmt_proxy" and not configured.qmt_account_snapshot_file
                    and application.state.qmt_market is not None):
                from .qmt_account_observation import QmtAccount

                try:
                    application.state.qmt_account = QmtAccount(application.state.qmt_market)
                except (OSError, ImportError, KeyError, TypeError, ValueError):
                    # 账户配置错误时保留行情服务，账户接口单独报告不可用。
                    pass
            if configured.observation_root:
                try:
                    application.state.observation_owner = observation_reader(configured.observation_root)
                except ObservationError as error:
                    application.state.observation_error = dict(code=error.code, detail=error.detail, status=error.status)
            application.state.watchlist_owner = (watchlist_owner_factory or WatchlistOwner)(configured.watchlist_root)
            if configured.watchlist_root:
                await _initialize_document(application.state.reader, application.state.watchlist_owner)
            business = bool(configured.wt_current_file) or all((configured.wt_status_file, configured.wt_control_id,
                configured.wt_instance_id))
            if configured.live_strategy_history_root and business:
                await _live_observation_call(application, application.state.live_strategy_performance.initialize, 10)
                application.state.live_observation_task = asyncio.create_task(_capture_live_observations(application))
            yield
        except BaseException as error:
            lifecycle_error = error
            raise
        finally:
            task_error = None
            task = application.state.live_observation_task
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except BaseException as error:
                    task_error = error
            # 取消HTTP不会终止已运行worker；关闭预算覆盖观察、报告及行情的原D。
            deadline = monotonic() + max(configured.wondertrader_market_timeout_seconds,
                                         OBSERVATION_REQUEST_SECONDS, BACKTEST_REQUEST_SECONDS, QMT_ACCOUNT_REQUEST_SECONDS) + .25
            errors = [task_error] if task_error is not None else []
            def close(owner, timeout):
                if owner is None:
                    return True
                try:
                    return owner.close(timeout)
                except BaseException as error:
                    errors.append(error)
                    return False
            close(application.state.watchlist_owner, 0)
            results = [close(owner, max(0,deadline-monotonic())) for owner in
                (*readers, application.state.backtest_reader,
                 application.state.position_quotes, application.state.watchlist_owner)]
            # 原读池退出后才关闭观察租约，保留任何未回收worker的责任。
            if all(results[:len(readers)]):
                for owner in (application.state.qmt_account, application.state.qmt_market, application.state.live_strategy_performance):
                    if owner is not None:
                        try:
                            owner.close()
                        except BaseException as error:
                            errors.append(error)
            application.state.shutdown_errors = tuple(errors)
            application.state.shutdown_complete = all(results) and not errors
            if errors:
                if lifecycle_error is not None:
                    lifecycle_error.add_note("观衡自有读取资源关闭异常，详见应用私有状态")
                elif len(errors)==1:
                    raise errors[0]
                else:
                    raise BaseExceptionGroup("观衡自有读取资源关闭异常",errors)

    production = {'openapi_url': None} if access_middleware is not None else {}
    application = FastAPI(title="观衡量化交易系统", lifespan=lifespan, **production)
    if access_middleware is None:
        application.add_middleware(LoopbackHostMiddleware)

        @application.get('/v1/auth/session', include_in_schema=False)
        def local_development():
            return JSONResponse({'mode': 'local-development'}, headers={'Cache-Control': 'no-store'})
    else:
        middleware, options = access_middleware
        application.add_middleware(middleware, **options)
        application.include_router(authentication)
    application.add_exception_handler(WatchlistError,watchlist_error)
    if management is not None:
        application.include_router(management)
    application.include_router(watchlist_router())
    application.include_router(workspace_routes.router(configured))
    # 直接通过通用宿主启动，不再经管理器策略预检接口
    application.include_router(run_control_router(configured, native_monitor,
        runtime_probe=runtime_probe,
        internal_authorize=manager_bridge.authorize_internal, runs_root=configured.runs_root,
        config_version=strategy_config_version, authenticated=access_middleware is not None))
    application.include_router(backtest_router(configured.backtest_archive_root))
    application.include_router(status_router(configured, market_client_factory, native_monitor, deployment_status))
    application.include_router(wt_runtime_router(configured))
    application.include_router(wt_business_router(configured, securities, market_client_factory,
                                                  account_equity_file=account_equity_file))
    application.add_exception_handler(ObservationError,observation_error)
    application.include_router(observation_router())
    application.include_router(security_router(securities))
    application.include_router(live_strategy_router(securities))
    application.include_router(strategy_target_history_router(configured))

    @application.exception_handler(RequestValidationError)
    async def invalid_request(request, _exception):
        detail = ("请求参数无效，请检查证券代码、周期、条数及带时区的时间"
                  if request.url.path.startswith("/v1/ui/market/chart/") else "请求参数无效，请检查必填项和参数格式")
        return JSONResponse(status_code=422, content={"detail": detail})

    @application.get("/health")
    async def health():
        return {"status":"ok","application":"guanheng","read_only":True}

    @application.get("/v1/ui/strategy-catalog")
    async def strategy_definitions(request: Request):
        if request.query_params or request.headers.get('content-length','0')!='0' or request.headers.get('transfer-encoding'):
            raise HTTPException(422,"策略目录不接受额外参数")
        from .wt_runtime_observation import RuntimeObservationConfig
        from .wt_business_observation import observe_strategy
        from .backtest_jobs import local_registrations
        registered = local_registrations(configured)
        deadline=monotonic()+2
        future=None
        try:
            if native_monitor:
                published = await _interactive_read(application.state.status_reader, lambda _: native_monitor.read(deadline), deadline)
                if published is None:
                    raise TimeoutError('WT monitor')
                registrations = {row.strategy_id: row for row in configured.strategy_registrations}
                rows = [dict(strategy_id=name, strategy_version=registrations[name].strategy_version if name in registrations else None)
                        for name in published['strategies']]
                running = None if published['running'] is None else []
                if published['running']:
                    running = [dict(row, status_label='策略组运行中') for row in rows]
                ctrl = getattr(application.state, 'strategy_control', None)
                if ctrl is not None:
                    seen_ids = {row['strategy_id'] for row in rows}
                    running_ids = {row['strategy_id'] for row in (running or [])}
                    cli_runs = [r for r in ctrl.discover_all_live_cli_runs()
                                if r.get('strategy_id') and r.get('state') in ('starting', 'running')]
                    for cli in cli_runs:
                        sid = cli['strategy_id']
                        entry = dict(strategy_id=sid, strategy_version=cli.get('strategy_version')
                                     or (registrations[sid].strategy_version if sid in registrations else None))
                        if sid not in seen_ids:
                            rows.append(entry)
                            seen_ids.add(sid)
                        if sid not in running_ids:
                            if running is None:
                                running = []
                            running.append(dict(entry, status_label='命令行运行中'))
                            running_ids.add(sid)
                catalog = strategy_catalog(rows, registered=registered, running=running)
            else:
                configuration=RuntimeObservationConfig.from_settings(configured)
                future=request.app.state.reader.submit(lambda _remaining:observe_strategy(configuration,deadline,include_activity=True),deadline)
                wrapped=asyncio.wrap_future(future)
                wrapped.add_done_callback(lambda done:None if done.cancelled()else done.exception())
                published=await asyncio.wait_for(asyncio.shield(wrapped),max(0,deadline-monotonic()))
                rows = published['strategies'] if 'strategies' in published else [published['strategy']]
                catalog = strategy_catalog(rows, registered=registered, running=published.get('running'))
        except Exception:
            if not registered:
                raise HTTPException(503, '策略目录本次读取失败，请重新读取') from None
            # WT读取失败时仍提供独立登记；运行状态由原接口核验。
            catalog = strategy_catalog(registered=registered)
        finally:
            if future is not None:
                future.cancel()
        return JSONResponse(content=catalog, headers={'Cache-Control': 'no-store'})

    panels = MonitorPanels(configured.native_wt_monitor_config) if native_monitor else None

    @application.get("/v1/ui/native-wt/monitor")
    async def wt_panel(request: Request, scope: str, panel: str, group_id: str = Query('', max_length=128),
                       member: str = Query('', max_length=128)):
        if panels is None:
            raise HTTPException(404, '尚未配置 WT 监控')
        if panel == 'logs':
            require_ui_origin(request, '运行日志仅接受同源请求')
            if not ui_control_allowed(request):
                raise HTTPException(403, '请登录观衡或使用本机页面查看运行日志')
        if panel not in PANELS.get(scope, {}) or (scope == 'portfolio' and member):
            raise HTTPException(422, '未知 WT 视图')
        deadline = monotonic() + 2
        try:
            data = await _interactive_read(application.state.status_reader,
                lambda _: panels.query(deadline, group_id, scope, panel, member), deadline)
            if data is None:
                raise TimeoutError()
        except Exception:
            raise HTTPException(503, 'WT 监控暂不可读取') from None
        return JSONResponse(data, headers={'Cache-Control': 'no-store'})

    @application.get("/v1/ui/strategy-allocation")
    async def strategy_allocation(
        group_id: str = Query('', max_length=128),
        strategy_id: str = Query('', max_length=128),
        member_id: str = Query('', max_length=192),
    ):
        from .strategy_allocation_view import build_strategy_allocation_view

        deadline = monotonic() + max(market_timeout, 15.0)
        ctrl = getattr(application.state, 'strategy_control', None)
        qmt = application.state.qmt_market
        result = await _interactive_read(
            application.state.market_reader,
            lambda _: build_strategy_allocation_view(
                configured,
                ctrl,
                qmt,
                securities,
                group_id=group_id,
                strategy_id=strategy_id,
                member_id=member_id,
                deadline=deadline,
            ),
            deadline,
        )
        if result is None:
            raise HTTPException(503, '分账视图读取繁忙或超时')
        return JSONResponse(content=result, headers={'Cache-Control': 'no-store'})

    @application.get("/v1/ui/native-wt/strategy-trades")
    async def native_strategy_trades(strategy_id: str = Query(pattern=r"^[A-Za-z0-9_.+@-]{1,64}$")):
        if native_monitor is None:
            raise HTTPException(404, '尚未配置原版 WT 监控')
        deadline = monotonic() + 2
        try:
            rows = await _interactive_read(application.state.status_reader, lambda _: native_monitor.read(deadline, strategy_id), deadline)
            if rows is None:
                raise TimeoutError('WT monitor')
        except LookupError:
            raise HTTPException(404, '该策略未在当前 WT 策略组登记') from None
        except Exception:
            raise HTTPException(503, '原版 WT 策略成交暂不可读取') from None
        return JSONResponse(dict(read_only=True, group_id=rows['group_id'], strategy_id=strategy_id,
                                 trades=rows['trades']), headers={'Cache-Control': 'no-store'})

    @application.get("/v1/ui/capabilities")
    async def capabilities():
        proxy = configured.uses_qmt_market
        available = (application.state.qmt_market is not None if proxy else
                     bool(configured.wondertrader_market_url and configured.wondertrader_market_token.get_secret_value()))
        source_settings = {"source": "qmt_proxy"} if proxy else {}
        periods = (["1m","5m","1d","1w","1mo"] if proxy else
                   ["1m","1d","1w","1mo"] if configured.wondertrader_history_semantics == "source" else ["1m","5m"])
        business=bool(configured.wt_current_file) or all((configured.wt_status_file,configured.wt_control_id,configured.wt_instance_id))
        execution = business or native_monitor is not None
        account = (bool(application.state.qmt_account or configured.qmt_account_snapshot_file)
                   if configured.account_source == "qmt_proxy" else business)
        def ability(enabled, reason):
            return dict(enabled=bool(enabled), reason=None if enabled else reason)
        access = dict(
            account=dict(ability(account, "尚未接入账户"), direct=application.state.qmt_account is not None),
            watchlist=ability(application.state.watchlist_owner and application.state.watchlist_owner.capability().get('editable'), "自选不可编辑"),
            backtest=ability(configured.backtest_archive_root and configured.strategy_root, "尚未配置回测"),
            strategy=ability(native_monitor and native_monitor.control_enabled() and bool(configured.runs_root),
                             "需要观衡管理器与已授权的 WT 监控服务"))
        access['strategy']['managed'] = native_monitor is not None
        return {"read_only":True,"permissions":access,"features":{
            "minute_chart":{"available":available,"periods":periods,"timeout_seconds":market_timeout,
                            "reason":None if available else "QMT Proxy 行情配置不可用" if proxy else "尚未配置WT行情读取连接",
                            **source_settings},
            "daily_chart":{"available":available and (proxy or configured.wondertrader_history_semantics=="source"),"periods":["1d","1w","1mo"],"read_only":True,"reason":None if available else "尚未配置WT日线读取连接"},
            "backtest":{"available":bool(configured.backtest_archive_root),"read_only":True,"reason":None if configured.backtest_archive_root else "尚未配置WT已保存的回测报告"},
            "personal_watchlist":application.state.watchlist_owner.capability() if application.state.watchlist_owner else {"available":False,"editable":False,"max_items":WATCHLIST_MAX_ITEMS,"scope":"personal-observation","affects_strategy":False,"reason":UNCONFIGURED},
            "account":{"available":account,"read_only":True,"scope":"account","datatypes":["position","order","deal","account"],
                       "timeout_seconds":QMT_ACCOUNT_REQUEST_SECONDS if application.state.qmt_account else 2,"reason":None if account else "尚未配置账户观察读取连接"},
            "operations":{"available":True,"read_only":True,"reason":None},
            "market_observation":{"available":application.state.observation_owner is not None,"read_only":True,"scope":"independent-observation","executable":False,"reason":None if application.state.observation_owner else "尚未配置独立市场观察数据"},
            "security_search":securities.capability(),
            "strategy_configuration":{"available":False,"editable":False,"max_versions":CONFIGURATION_MAX_VERSIONS,"scope":"wt-configuration-observation","runtime_effect":False,"reason":"实际配置由WT入口维护"},
            "strategy":{"available":True,"read_only":True,"reason":None},
            "native_wt_monitor":{"available":native_monitor is not None,"read_only":True,"reason":None},
            "execution":{"available":execution,"read_only":True,"reason":None if execution else "尚未配置WT策略观察读取连接"}}}

    async def _interactive_read(reader, operation, deadline):
        future = None
        try:
            future = reader.submit(operation, deadline)
            wrapped = asyncio.wrap_future(future)
            wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            return await asyncio.wait_for(asyncio.shield(wrapped), max(0, deadline - monotonic()))
        except (ReadCapacityError, TimeoutError):
            return None
        finally:
            if future is not None:
                future.cancel()

    install_filters(application)
    install_feed(application, panels, _interactive_read)

    @application.get("/v1/ui/market/quote/{symbol}")
    async def market_quote(symbol: str):
        try:
            symbol = normalize_chart_symbol(symbol)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        qmt = application.state.qmt_market
        if qmt is None:
            if not configured.uses_qmt_market:
                raise HTTPException(501, UNMIGRATED_REASON)
            raise HTTPException(503, "QMT Proxy 行情配置不可用")
        deadline = monotonic() + market_timeout
        result = await _interactive_read(application.state.market_reader, lambda _: qmt.quote(symbol, deadline), deadline)
        if result is None:
            raise HTTPException(503, "QMT Proxy 报价读取繁忙或超时")
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})

    async def read_chart(symbol, period, limit, before, daily_limit, years, deadline,
                         calendar_days=None, calendar_months=None, from_date=None, archive_bounds=False, trading_days=None):
        if configured.uses_qmt_market:
            from .qmt_market import empty_chart
            qmt = application.state.qmt_market
            if qmt is None:
                return empty_chart(symbol, period, "QMT Proxy 行情配置不可用")
            result = await _interactive_read(
                application.state.market_reader, lambda _: qmt.chart(symbol, period, limit, before, deadline, daily_limit=daily_limit,
                                         years=years, calendar_days=calendar_days, calendar_months=calendar_months,
                                         from_date=from_date, archive_bounds=archive_bounds, trading_days=trading_days), deadline)
            return result if result is not None else empty_chart(symbol, period, "QMT Proxy 行情读取繁忙或超时")
        remaining = deadline - monotonic()
        if remaining <= 0:
            return unavailable_native_chart(symbol, period, "WonderTrader 行情读取预算已耗尽")
        try:
            future = application.state.market_reader.submit(
                lambda budget: build_native_chart(
                    symbol=symbol, period=period, limit=limit, before=before,
                    settings=configured, client_factory=market_client_factory,
                    timeout_seconds=budget, daily_limit=daily_limit, years=years,
                    calendar_days=calendar_days, calendar_months=calendar_months,
                    from_date=from_date, archive_bounds=archive_bounds,
                ), deadline,
            )
            wrapped = asyncio.wrap_future(future)
            # HTTP已超时后worker仍可能按来源截止结束；消费晚到异常，避免事件环告警。
            wrapped.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
            try:
                return await asyncio.wait_for(asyncio.shield(wrapped), max(0, deadline - monotonic()))
            except (TimeoutError, asyncio.CancelledError):
                # 已运行调用仍归worker拥有；排队调用取消后不会再访问来源。
                future.cancel()
                if asyncio.current_task().cancelling():
                    raise
                return unavailable_native_chart(symbol, period, "WonderTrader 行情读取超时，请稍后重试")
        except (ReadCapacityError, TimeoutError):
            return unavailable_native_chart(symbol, period, "WonderTrader 行情读取繁忙或已停止，请稍后重试")

    @application.get("/v1/ui/market/chart/{symbol}", response_model=MarketChartBundle)
    async def market_chart(
        symbol: str, period: str = Query(default="1m", pattern=r"^(1m|5m|1d|1w|1mo)$"),
        limit: int | None = Query(default=None, ge=1, le=2000), before: datetime | None = None,
        daily_limit: int | None = Query(default=None, ge=1, le=2000),
        years: int | None = Query(default=None, ge=1),
        calendar_days: int | None = Query(default=None, ge=1, le=31),
        calendar_months: int | None = Query(default=None, ge=1, le=12),
        from_date: date | None = None, archive_bounds: bool = False,
        trading_days: int | None = Query(default=None, ge=1, le=MAX_MINUTE_TRADING_DAYS),
        benchmark_symbol: str | None = None, feature_version: str | None = None,
    ):
        try:
            symbol = normalize_chart_symbol(symbol)
            if benchmark_symbol:
                benchmark_symbol = normalize_chart_symbol(benchmark_symbol)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        limit = (60 if period == "1d" else 240) if limit is None else limit
        if daily_limit is not None and period not in ("1w", "1mo"):
            raise HTTPException(422, "daily_limit 仅用于周线和月线")
        if years is not None and period not in ("1d", "1w", "1mo"):
            raise HTTPException(422, "years 仅用于日线、周线和月线")
        if (calendar_days is not None or calendar_months is not None) and period not in ("1d", "1w", "1mo"):
            raise HTTPException(422, "公历日月范围仅适用于日、周、月线")
        if from_date is not None and period not in ("1d", "1w", "1mo"):
            raise HTTPException(422, "起始日期仅适用于日、周、月线")
        if trading_days is not None and (
            not configured.uses_qmt_market or period not in ("1m", "5m") or benchmark_symbol
        ):
            raise HTTPException(422, "交易日窗口仅适用于 QMT 单标的分钟行情")
        if sum(value is not None for value in (daily_limit, years, calendar_days, calendar_months, from_date)) > 1:
            raise HTTPException(422, "每次仅可选择一种日线范围")
        if archive_bounds and (period != "1d" or limit != 1 or benchmark_symbol or any(
            value is not None for value in (daily_limit, years, calendar_days, calendar_months, from_date, before)
        )):
            raise HTTPException(422, "归档边界读取使用日线单根查询")
        if feature_version is not None or (before is not None and before.utcoffset() is None):
            raise HTTPException(422, "行情查询须使用带时区的时间，且不接受旧feature_version")
        # 主图与基准共享同一绝对截止；每个worker真正执行时再次扣除排队时间。
        deadline = monotonic() + market_timeout
        chart = await read_chart(symbol, period, limit, before, daily_limit, years, deadline,
                                 calendar_days, calendar_months, from_date, archive_bounds, trading_days)
        unavailable = {"strategy", "bridge"}
        benchmark = None
        if benchmark_symbol and benchmark_symbol != symbol:
            # 主图空或失败时，附加读取没有对齐窗口；明确缺项并保留来源预算。
            source = (
                await read_chart(benchmark_symbol, period, limit, before, daily_limit, years, deadline, calendar_days, calendar_months, from_date)
                if chart.data_available else unavailable_native_chart(
                    benchmark_symbol, period, "主图无可用行情，基准暂不读取"
                )
            )
            benchmark = MarketChartBenchmark(
                symbol=benchmark_symbol,
                points=[MarketChartBenchmarkPoint(occurred_at=c.occurred_at, close=c.close) for c in source.candles],
                data_available=source.data_available, missing_reason=source.missing_reason,
            )
            if not source.data_available:
                unavailable.add("benchmark")
        return MarketChartBundle.model_validate({
            **chart.model_dump(), "benchmark": benchmark,
            "overlay_unavailable_sources": sorted(unavailable),
        })

    @application.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"])
    async def unmigrated(path: str, request: Request):
        parts = path.split("/")
        domain = parts[1] if len(parts) > 1 and parts[0] == "ui" else parts[0]
        # 退役产品不再使用“正在迁入”的承诺；旧链接只返回明确结束状态。
        retired = domain in {"news", "news-collector", "research", "research-reports", "grafana"}
        if domain == "research-data":
            offset = 2 if parts[0] == "ui" else 1
            retired = len(parts) <= offset or parts[offset] != "market-observation"
        if retired:
            raise HTTPException(410, "该功能已退出产品范围")
        if domain in {"strategy-configurations", "backtest", "account", "qmt-host", "qmt-collection", "qmt-history-preparation", "source-market", "execution-process", "strategy-runtime", "operations"}:
            if request.method != 'GET':
                raise HTTPException(405, "运行、配置和保存由WT入口负责；观衡仅查询已发布结果", headers={"Allow":"GET"})
            if domain in {"strategy-configurations", "backtest"}:
                raise HTTPException(503, "WT公开任务或配置观察尚未接入，请维护人员核对读取连接")
        if domain == "strategy-runtime":
            raise HTTPException(503, "WT策略业务观察尚未接入，请维护人员核对公开读取配置")
        raise HTTPException(501, UNMIGRATED_REASON)

    directory = Path(static_directory) if static_directory is not None else Path(__file__).parent / "static"
    if directory.is_dir() and (directory / "index.html").is_file():
        if (directory / "assets").is_dir():
            # Windows 可将 .js 登记为 text/plain，模块脚本需显式提供 JavaScript MIME 类型。
            mimetypes.add_type("text/javascript", ".js")
            application.mount("/assets", StaticFiles(directory=directory / "assets"), name="assets")

        @application.get("/{path:path}", include_in_schema=False)
        async def frontend(path: str):
            if access_middleware is not None and path.split('/', 1)[0] in {'admin', 'internal', 'v1'}:
                raise HTTPException(404)
            return FileResponse(directory / "index.html")
    else:
        @application.get("/", include_in_schema=False)
        async def no_frontend():
            raise HTTPException(501, "观衡浏览器制品尚未安装，请先构建并配置静态目录")
    return application
