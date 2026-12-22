"""从WRI/NRT-R20公开定位读取原结果；消费者不持有执行进程或金融状态。"""
from datetime import datetime,timezone
import math
import re
from time import monotonic

from .contracts.account import AccountOverviewV3,AccountGroupV3,NativeAccountSource,AccountRow,AccountField
from .account_projection import FIELD_MAP,unknown
from .wt_runtime_observation import (
    RuntimeObservationConfig, read_runtime_snapshot, resolve_runtime_configuration,
    read_execution_reference, same_execution_reference,
)
from .strategy_runtime_projection import project_strategy, project_strategies
from .published_json import read_published




def _check(deadline):
    if monotonic()>=deadline:raise TimeoutError('WT业务观察读取超过本次时间')


def read_business(configuration,deadline):
    """一次原截止内核WRI→原ready→v2结果→WRI身份，原文件均以SDK只读句柄取得。

    WRI快照沿SDK64KiB，结果沿原观察器4MiB共享删除读取；不扫描或改写运行文件。
    文件修改时间与原P/A接收/副本发布时刻分别拥有，停止后结果保留历史身份。
    """
    configuration=resolve_runtime_configuration(configuration,deadline)
    if configuration is None:return None,None,'unconfigured'
    before=read_runtime_snapshot(configuration,deadline).value
    reference,path=read_execution_reference(before,deadline)
    if reference is None:return None,None,before['state']
    control,pid=reference['control_id'],reference['pid']
    value=read_published(path,deadline)
    if not (value.get('schema')=='guanheng.configured-cta-observation.v2'
            and value.get('control_id')==control and type(value.get('pid')) is int and value['pid']==pid):
        raise ValueError('WT 业务发布字段或控制代无效')
    strategies=value['strategies']
    if not (isinstance(strategies, dict)):
        raise ValueError('WT 业务发布字段或控制代无效')
    after=read_runtime_snapshot(configuration,deadline).value
    execution = after['components'].get('execution', {})
    if (after['pid'] != before['pid'] or execution.get('pid') != pid
            or not same_execution_reference(execution.get('business_observation'), reference)):
        raise ValueError('WT 业务发布字段或控制代无效')
    _check(deadline)
    return strategies,reference,after['state']


def _stamp(value):
    if not (type(value) is int and 0<value<253402300800000):
        raise ValueError('WT 业务发布字段或控制代无效')
    return datetime.fromtimestamp(value/1000,timezone.utc).isoformat()


def _number(value,*,quantity=False):
    if not (type(value) in (int,float) and math.isfinite(value) and abs(value)<=9007199254740991
            and (not quantity or value>=0)):
        raise ValueError('WT 业务发布字段或控制代无效')
    return AccountField(availability='present',value=value)


def project_broker(strategies,configuration,reference,runtime_state):
    """原P/A逐组复制；不推导成本、成交、交易日、账号、环境或交易准入。"""
    source=None
    if configuration is not None:
        scope = configuration.control_id
        if reference:
            scope = f"{scope}:{reference['control_id']}"
        source=NativeAccountSource(scope_id=scope)
    groups={kind:AccountGroupV3(datatype=kind,status='unavailable',source=source,
        reason='WT现有观察未提供此类数据') for kind in ('position','order','deal','account')}
    report=(strategies or {}).get('resonance-regime-v1')
    broker=report.get('broker_observation') if type(report) is dict else None
    if broker is not None:
        if not (type(broker) is dict):
            raise ValueError('WT 业务发布字段或控制代无效')
        for kind,flag,revision,received in (('position','positions_known','position_revision','position_received_ms'),
                                          ('account','account_known','account_revision','account_received_ms')):
            try:
                if not (type(broker.get(flag)) is bool):
                    raise ValueError('WT 业务发布字段或控制代无效')
                if not broker[flag]:continue
                rev=broker.get(revision)
                if not (type(rev) is int and 0<rev<=9007199254740991):
                    raise ValueError('WT 业务发布字段或控制代无效')
                stamp,published=_stamp(broker.get(received)),_stamp(broker.get('published_epoch_ms'))
                rows=[]
                if kind=='account':
                    fields={key:unknown() for key in FIELD_MAP[kind]}
                    fields.update(total_asset=_number(broker.get('balance')),available=_number(broker.get('available')))
                    rows=[AccountRow(fields=fields)]
                else:
                    positions=broker.get('positions')
                    if not (type(positions) is list and len(positions)<=4096):
                        raise ValueError('WT 业务发布字段或控制代无效')
                    seen=set()
                    for p in positions:
                        if not (type(p) is dict and type(p.get('symbol')) is str and 0<len(p['symbol'])<=64
                                and re.fullmatch(r'[A-Z][A-Z0-9_]{0,15}\.[A-Z0-9_]{1,16}\.[A-Za-z0-9_]{1,16}',p['symbol']) is not None
                                and type(p.get('is_long')) is bool):
                            raise ValueError('WT 业务发布字段或控制代无效')
                        key=p['symbol'],p['is_long']
                        if not (key not in seen):
                            raise ValueError('WT 业务发布字段或控制代无效')
                        seen.add(key)
                        quantity,sellable=_number(p.get('quantity'),quantity=True),_number(p.get('sellable'),quantity=True)
                        if not (sellable.value<=quantity.value):
                            raise ValueError('WT 业务发布字段或控制代无效')
                        match=re.fullmatch(r'(SSE|SZSE)\.[A-Za-z0-9_]+\.([0-9]{6})',p['symbol'])
                        identity={'m_strInstrumentID':match[2],'m_strExchangeID':'SH' if match[1]=='SSE' else 'SZ'} if match else {'wt_symbol':p['symbol']}
                        fields={key:unknown() for key in FIELD_MAP[kind]}
                        fields.update(quantity=quantity,sellable=sellable,direction=AccountField(availability='present',value='多头' if p['is_long'] else '空头'))
                        rows.append(AccountRow(identity=identity,fields=fields))
                stale = kind=='position' and report.get('reason')=='broker_position_stale'
                groups[kind]=AccountGroupV3(datatype=kind,status='complete',rows=rows,source=source,
                    received_at=stamp,published_at=published,revision=rev,
                    reason='WT提示持仓观察已过期；下方保留原持仓和原接收时间。' if stale else None)
            except (ValueError,TypeError,KeyError,OverflowError,OSError):
                groups[kind].reason='此类WT观察格式或时间无效，本次保持缺失'
    available=any(g.status=='complete' for g in groups.values())
    reason='WT最近发布的券商观察；持仓和资金保留各自接收时间，委托与成交明细尚未提供。'
    if runtime_state not in ('ready','unconfigured'):
        label={'new':'待启动','starting':'启动中','stopping':'停止中','closed':'已停止','faulted':'失败'}[runtime_state]
        reason='WT最近发布状态为'+label+'；下方保留其最后完整观察及原时间。'
    return AccountOverviewV3(status='partial' if available else 'unavailable',trade_date=unknown('WT现有观察未提供券商交易日'),
        groups=groups,reason=reason,runtime_state=runtime_state,observed_at=datetime.now(timezone.utc).isoformat())


def observe_account(configuration,deadline):
    configuration=resolve_runtime_configuration(configuration,deadline)
    strategies,reference,state=read_business(configuration,deadline)
    result=project_broker(strategies,configuration,reference,state);_check(deadline)
    return result


def observe_strategy(configuration,deadline,strategy_id=None,*,include_activity=False):
    configuration=resolve_runtime_configuration(configuration,deadline)
    strategies,reference,state=read_business(configuration,deadline)
    projected=project_strategy(dict(schema='guanheng.configured-cta-observation.v1',strategies=strategies),runtime_state=state,strategy_id=strategy_id) if strategies is not None else None
    all_strategies=project_strategies(dict(schema='guanheng.configured-cta-observation.v1',strategies=strategies),runtime_state=state) if strategies is not None else []
    _check(deadline)
    result=dict(state='available' if projected else 'waiting' if configuration else 'unconfigured',
                strategy=projected,strategies=all_strategies,runtime_state=state)
    if configuration and strategies is None:
        runtime=read_runtime_snapshot(configuration,deadline).value
        if 'execution' not in runtime['components']:
            result['execution_state']='not_started'
    if include_activity:
        result['running'] = None  # 原运行状态未核实时为空；空列表表示已核无运行策略。
        if configuration is not None and (state != 'ready' or result.get('execution_state') == 'not_started'):
            result['running'] = []
        elif configuration is not None and reference is not None:
            from .live_strategy_performance import execution_process_state
            from .observer_strategy_details import _execution_lifecycle
            try:
                lifecycle = _execution_lifecycle(reference, deadline)
                runtime = read_runtime_snapshot(configuration, deadline).value
                execution = runtime['components'].get('execution', {})
                if same_execution_reference(execution.get('business_observation'), reference):
                    running, active = execution_process_state(runtime, reference, lifecycle)
                    if running:
                        result['running'] = all_strategies or None
                    elif active is False or runtime['state'] != 'ready' or execution.get('state') != 'ready':
                        result['running'] = []
            except (ValueError, OSError, TimeoutError):
                pass  # 运行资格独立降级，原策略目录仍可读。
    return result


_WT_EXCHANGE = {'SSE': 'SH', 'SZSE': 'SZ', 'BSE': 'BJ'}


def _account_security_names(body: dict, securities) -> dict[str, str]:
    if securities is None or not getattr(securities, 'available', False):
        return {}
    symbols: set[str] = set()
    for group in body.get('groups', {}).values():
        for row in group.get('rows', ()):
            identity = row.get('identity') or {}
            code, exchange = identity.get('m_strInstrumentID'), identity.get('m_strExchangeID')
            if code and exchange:
                symbols.add(f'{code}.{exchange}')
                continue
            native = identity.get('wt_symbol')
            if not native:
                continue
            match = re.fullmatch(r'(SSE|SZSE|BSE)\.(?:[A-Z]+\.)?(\d{6})', native)
            symbols.add(f'{match.group(2)}.{_WT_EXCHANGE[match.group(1)]}' if match else native)
    return {sym: name for sym in sorted(symbols) if (name := securities.name(sym))}


def router(settings, securities=None, market_client_factory=None, *, account_equity_file=None):
    """账户与策略查询共用 Web 读池，各自在请求截止内完成。"""
    import asyncio
    from fastapi import APIRouter,HTTPException,Request
    from fastapi.responses import JSONResponse
    from .operations import utc_now
    from .qmt_account_observation import REQUEST_SECONDS, observe_proxy_account, project_account_view
    from .account_equity_history import AccountEquityHistory
    equity_history = AccountEquityHistory(account_equity_file)
    configuration,invalid=None,False
    try:configuration=RuntimeObservationConfig.from_settings(settings)
    except (ValueError,TypeError):invalid=True
    routes=APIRouter()
    from .observer_strategy_details import router as details_router
    routes.include_router(details_router(settings,configuration,invalid,securities,market_client_factory))
    @routes.get('/v1/ui/account/overview')
    @routes.get('/v1/ui/strategy-runtime')
    async def read(request:Request):
        strategy=request.url.path.endswith('strategy-runtime')
        params=list(request.query_params.multi_items());selected=request.query_params.get('strategy_id')
        equity_days = request.query_params.get('equity_days')
        invalid_account_query = bool(params) and (len(params) != 1 or equity_days not in ('7', '30'))
        if ((invalid_account_query if not strategy else len(params)>1 or any(k!='strategy_id'for k,v in params)
                or selected is not None and not re.fullmatch(r'[A-Za-z0-9_.+@-]{1,64}',selected))
                or request.headers.get('content-length','0')!='0' or request.headers.get('transfer-encoding')):
            raise HTTPException(422,'业务观察查询参数无效')
        direct = request.app.state.qmt_account if not strategy and settings.account_source == "qmt_proxy" else None
        future = None
        started_at = monotonic()
        deadline = started_at + (REQUEST_SECONDS if direct is not None else 2)
        try:
            if invalid and (strategy or settings.account_source != 'qmt_proxy'):
                raise ValueError('invalid WT reading configuration')
            if strategy:operation=lambda config,cutoff:observe_strategy(config,cutoff,selected)
            elif settings.account_source == 'qmt_proxy':
                if not settings.qmt_account_snapshot_file:
                    if direct is None:
                        operation = lambda _config, _cutoff: project_account_view(
                            reason="QMT Proxy 账户连接不可用，请核对只读配对", runtime_state="unconfigured")
                    else:
                        operation = lambda _config, cutoff: direct.observe(cutoff, started_at=started_at)
                else:
                    operation = lambda _config, cutoff: observe_proxy_account(settings.qmt_account_snapshot_file, cutoff)
            elif settings.account_source=='wt_account_publication':
                from .account_publication import observe_published_account
                operation=observe_published_account
            else:operation=observe_account
            reader = request.app.state.reader if strategy else request.app.state.account_reader
            def project(_remaining):
                value = operation(configuration, deadline)
                if strategy:
                    return dict(schema_version='guanheng.strategy-runtime.v1', read_only=True, observed_at=utc_now(), **value)
                body = value.model_dump(mode='json')
                names = _account_security_names(body, securities)
                if names:
                    body['security_names'] = names
                days = int(equity_days) if equity_days else None
                # A best-effort history update must leave time to return the account observation.
                if account_equity_file is not None and deadline - monotonic() < 0.35:
                    history = {'points': [], 'reason': '本次账户读取已接近截止，请稍后查看估值历史'}
                else:
                    history = equity_history.observe(value, days)
                if days is not None:
                    body['equity_history'] = history
                return body

            future = reader.submit(project, deadline)
            wrapped=asyncio.wrap_future(future)
            wrapped.add_done_callback(lambda done:None if done.cancelled() else done.exception())
            body=await asyncio.wait_for(asyncio.shield(wrapped),max(0,deadline-monotonic()))
            return JSONResponse(body,headers={'Cache-Control':'no-store'})
        except Exception:
            raise HTTPException(503,'WT业务观察暂时无法更新，请核对来源后重新读取') from None
        finally:
            if future is not None:future.cancel()
    return routes
