"""复用行情连接查询账户，并将查询结果转换为观衡账户视图。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
from threading import Lock
from concurrent.futures import ThreadPoolExecutor, wait
from time import monotonic, time_ns
from uuid import uuid4

from .account_projection import DATATYPES, FIELD_MAP, integer, require, unknown
from .contracts.account import AccountField, AccountGroupV3, AccountOverviewV3, AccountRow, ProxyAccountSource
from .published_json import read_published

# 允许采集器错过一轮和遇到完整查询截止，避免长期显示停止前的数据为本轮结果。
MAX_AGE_SECONDS = 45
REQUEST_SECONDS = 12
ROUTE_RESERVE_SECONDS = 0.75
CACHE_SECONDS = 3
# 临近新鲜期末尾时允许一次提前读取。慢分项仍按原接收时间计龄。
REFRESH_AHEAD_SECONDS = .5
REFRESH_WAIT_SECONDS = .2
MAX_ROWS = 4096
CHINA_TIME = timezone(timedelta(hours=8))
QUERIES = (
    ('account', 'GetAccount', None),
    ('position', 'ListPositions', 'positions'),
    ('order', 'ListOrders', 'orders'),
    ('deal', 'ListFills', 'fills'),
)
ERRORS = {
    'PERMISSION_DENIED': '当前客户端未获此账户查询授权',
    'UNAVAILABLE': 'QMT Proxy 或 Agent 未连接',
    'DEADLINE_EXCEEDED': '本轮查询超时',
    'FAILED_PRECONDITION': 'QMT Proxy 当前账户路由未就绪',
    'INVALID_OBSERVATION': '来源、分页或字段校验失败',
}


def project_account_view(frame=None, *, reason, runtime_state, max_age=None):
    now = datetime.now(timezone.utc)
    source = None
    result = dict(status='unavailable', runtime_state=runtime_state,
                  observed_at=now.isoformat(), trade_date=unknown('券商交易日暂不可核实'))
    groups = {kind: AccountGroupV3(datatype=kind, status='unavailable', reason=reason) for kind in DATATYPES}
    if frame is not None:
        require(integer(frame['revision'], 1))
        source = ProxyAccountSource(scope_id=frame['scope'], environment=frame['environment'])
        published = datetime.fromtimestamp(frame['published_ms']/1000, timezone.utc)
        if max_age is not None:
            require(published <= now)
        else:
            # 直查批次依靠单调时钟计龄。墙钟回拨时只校正展示时间的先后关系。
            published = min(published, now)
        stale = max_age is not None and (now-published).total_seconds() > max_age
        result['runtime_state'] = 'faulted' if stale else 'ready'
        days = []
        for kind, group in groups.items():
            group.source = source
            batch = frame['groups'][kind]
            if stale or 'error' in batch:
                group.reason = ('QMT Proxy 账户采集快照已超时' if stale else
                                ERRORS.get(batch['error'], '本轮 QMT Proxy 查询失败'))
                continue
            received = datetime.fromtimestamp(batch['received_ms']/1000, timezone.utc)
            if 'freshness' in batch:
                received = min(received, published)
            require(received <= published and len(batch['rows']) <= MAX_ROWS)
            allowed = FIELD_MAP[kind].keys() | ({'market_value'} if kind == 'account' else
                                                {'direction'} if kind == 'position' else set())
            if kind == 'order' and 'freshness' in batch:
                allowed |= {'normalized_status', 'working_quantity', 'average_fill_price', 'status_message'}
            rows = [AccountRow(identity=row['identity'], fields={
                key: unknown() if row['fields'].get(key) is None else
                AccountField(availability='present', value=row['fields'][key]) for key in sorted(allowed)
            }) for row in batch['rows']]
            groups[kind] = AccountGroupV3(datatype=kind, status='complete', rows=rows, source=source,
                                          received_at=received.isoformat(), published_at=published.isoformat(),
                                          revision=frame['revision'])
            if 'freshness' in batch:
                groups[kind] = groups[kind].model_copy(update=dict(
                    scope_id=frame['scope'], trading_day=batch['trading_day'],
                    observed_at=datetime.fromtimestamp(batch['observed_ms']/1000, timezone.utc).isoformat(),
                    valid_for_ms=batch['valid_for_ms'], freshness=batch['freshness']))
            days.append(batch['trading_day'])
        if len(days) == len(DATATYPES) and len(set(days)) == 1:
            result.update(status='complete', trade_date=AccountField(availability='present', value=days[0]))
            reason = 'QMT Proxy 账户查询完成'
        elif days:
            result['status'] = 'partial'
            reason = ('查询跨越券商交易日；可用批次保留各自查询时间' if len(set(days)) > 1
                      else 'QMT Proxy 部分账户查询已完成')
        else:
            reason = ('QMT Proxy 账户采集已超时' if stale else '本轮 QMT Proxy 账户数据不可用')
    return AccountOverviewV3(**result, groups=groups, reason=reason)


def observe_proxy_account(filename, deadline):
    """读取已有独立部署显式配置的账户快照。"""
    frame = None
    if filename:
        try:
            frame = read_published(Path(filename), deadline)
            require(frame['schema'] == 'guanheng.qmt-proxy-account.v1')
        except FileNotFoundError:
            pass
    return project_account_view(frame, max_age=MAX_AGE_SECONDS,
                                reason='等待 QMT Proxy 首轮账户采集' if filename else '尚未配置 QMT Proxy 账户来源',
                                runtime_state='starting' if filename else 'unconfigured')


def _optional(row, field, convert=lambda value: value):
    return convert(getattr(row, field)) if row.HasField(field) else None


def _amount(value):
    require(re.fullmatch(r'-?[0-9]{1,16}(?:\.[0-9]{1,18})?', value) and abs(Decimal(value)) <= 2**53-1)
    return value


def _row(kind, row):
    if kind == 'account':
        fields = {name: _optional(row, source, _amount) for name, source in (
            ('total_asset', 'total_assets'), ('available', 'available_cash'),
            ('frozen_cash', 'frozen_cash'), ('market_value', 'market_value'),
            ('previous_balance', 'previous_balance'), ('commission', 'commission'),
            ('frozen_margin', 'frozen_margin'), ('frozen_commission', 'frozen_commission'),
            ('position_profit', 'position_profit'), ('float_profit', 'float_profit'))}
        require(fields['total_asset'] is not None or fields['available'] is not None)
        return dict(identity={}, fields=fields)

    match = re.fullmatch(r'([0-9]{6})\.(SH|SZ|BJ)', row.instrument.stock_code)
    require(match is not None)
    code, exchange = match.groups()
    identity = dict(m_strInstrumentID=code, m_strExchangeID=exchange)
    if kind == 'position':
        sellable = _optional(row, 'sellable_quantity')
        require(sellable is None or sellable <= row.quantity)
        fields = dict(
            quantity=row.quantity,
            sellable=sellable,
            direction='多头',
            yesterday=_optional(row, 'yesterday_quantity'),
            frozen=_optional(row, 'frozen_quantity'),
            onroad=_optional(row, 'onroad_quantity'),
            average_price=_optional(row, 'average_price', _amount),
            open_price=_optional(row, 'open_price', _amount),
            market_value=_optional(row, 'market_value', _amount),
            position_profit=_optional(row, 'position_profit', _amount),
            float_profit=_optional(row, 'float_profit', _amount),
        )
    else:
        identity['m_strOrderSysID'] = row.broker_order_id
        side = {1: 48, 2: 49}.get(row.side)
        if kind == 'order':
            fields = dict(side=side, quantity=row.ordered_quantity, filled=row.filled_quantity,
                          price=_optional(row, 'limit_price', _amount), state=_optional(row, 'source_order_status'))
            require(row.filled_quantity <= row.ordered_quantity)
            states = ('unknown', 'pending', 'accepted', 'partially_filled', 'filled', 'cancel_pending', 'canceled', 'rejected')
            state = states[row.status] if 0 <= row.status < len(states) else 'unknown'
            working = None if state == 'unknown' else (0 if state in ('canceled', 'filled', 'rejected')
                                                        else row.ordered_quantity - row.filled_quantity)
            fields.update(remaining=row.ordered_quantity - row.filled_quantity,
                          normalized_status=state, working_quantity=working,
                          average_fill_price=_optional(row, 'average_fill_price', _amount),
                          status_message=_optional(row, 'status_message'))
            stamp = _optional(row, 'created_at_ms')
        else:
            identity['m_strTradeID'] = row.execution_id
            fields = dict(side=side, quantity=row.quantity, price=_amount(row.price))
            stamp = _optional(row, 'executed_at_ms')
        if stamp is not None:
            observed = datetime.fromtimestamp(stamp / 1000, CHINA_TIME)
            fields.update(date=observed.date().isoformat(), time=observed.strftime('%H:%M:%S'))
    require(all(re.fullmatch(r'[!-~]{1,128}', value) for value in identity.values()))
    require(all(abs(value) <= 2**53-1 for value in fields.values() if type(value) is int))
    return dict(identity=identity, fields=fields)


class RouteChanged(ValueError):
    pass


class QmtAccount:
    """连接由行情模块持有。每类观测独立刷新，只在同代内复用。"""

    def __init__(self, market):
        from qmt.proxy.v1 import accounts_pb2, accounts_pb2_grpc

        self.market = market
        self.pb = accounts_pb2
        self.stub = accounts_pb2_grpc.AccountQueryServiceStub(market.channel)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='account')
        self.lock = Lock()
        self.probe = Lock()
        self.revision = 0
        self._clear()

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _clear(self):
        self.route = self.day = self.scope = self.history_scope = None
        self.batches = {}
        self.pending = {}
        self.errors = {}

    def _route(self, deadline, expected_scope=None):
        # 串行核验轻量状态，避免先发请求晚返回后把代际倒退。
        if not self.probe.acquire(timeout=max(0, deadline-monotonic())):
            raise TimeoutError
        try:
            with self.lock:
                scope = self.scope
                if expected_scope is not None and scope != expected_scope:
                    raise RouteChanged
            info = self.market.runtime(deadline)
            a = info.account
            require(info.HasField('account') and a.route_committed and a.binding_id and info.source_id
                    and a.route_epoch and a.active_trade_route in ('local_paper', 'qmt_counter')
                    and a.account_environment in ('simulation', 'live')
                    and (a.active_trade_route == 'local_paper') == bool(a.paper_ledger_generation)
                    and all(op in info.operations for _, op, _ in QUERIES))
            from .manager_bridge import identity_digest
            identity = identity_digest(info.source_id, a.binding_id, a.active_trade_route, a.route_epoch,
                                       a.paper_ledger_generation)
            route = (identity, info.process_generation, a.account_environment, a.binding_id, a.active_trade_route)
            day = datetime.strptime(str(a.trading_day), '%Y%m%d').date().isoformat() if a.trading_day else None
            with self.lock:
                if self.scope != scope:
                    raise RouteChanged
                effective_day = max(self.day, day) if (self.route == route and self.day and day) else day
                if self.route != route or (self.day and effective_day != self.day):
                    self._clear()
                    self.scope = uuid4().hex
                    self.history_scope = (info.source_id, a.binding_id, a.active_trade_route,
                                          a.account_environment, a.paper_ledger_generation)
                self.route, self.day = route, effective_day
                return self.scope, route, self.day
        except RouteChanged:
            raise
        except (ValueError, self.market.grpc.RpcError) as exc:
            if isinstance(exc, self.market.grpc.RpcError) and exc.code().name == 'DEADLINE_EXCEEDED':
                raise TimeoutError from exc
            with self.lock:
                if self.scope == scope:
                    self._clear()
            raise RouteChanged from exc
        finally:
            self.probe.release()

    def context(self):
        result = dict(status='unavailable', scope_id=None, trading_day=None, environment=None, label='账户待核验')
        try:
            scope, route, day = self._route(monotonic() + 1)
            label = '本地仿真' if route[4] == 'local_paper' else ('实盘柜台' if route[2] == 'live' else '仿真柜台')
            result.update(status='ready', scope_id=scope, trading_day=day, environment=route[2], label=label)
        except (RouteChanged, TimeoutError):
            pass
        return dict(result, observed_at=datetime.now(timezone.utc).isoformat())

    def _batch(self, kind, method, field, route, deadline):
        from .manager_bridge import identity_digest
        request_type = self.pb.AccountListRequest if field else self.pb.AccountRequest
        request = request_type(binding_id=route[3])
        options = {'metadata': (('x-qmt-paper-only', '1'),)} if route[4] == 'local_paper' else {}
        rows, seen, observation, fills = [], set(), None, {}
        while True:
            reply = getattr(self.stub, method)(request, timeout=self.market.remaining(deadline), **options)
            observed = reply.info.observation if field else reply.observation
            key = identity_digest(observed.source_id, observed.binding_id, observed.active_trade_route,
                                  observed.route_epoch, observed.paper_ledger_generation)
            if (key != route[0] or observed.process_generation != route[1] or observed.account_environment != route[2]
                    or (observation is not None and observation != observed)):
                raise RouteChanged
            require(0 < observed.observed_at_ms <= time_ns() // 1_000_000 + 2000)
            observation = observed
            batch = getattr(reply, field) if field else (reply,)
            require(len(rows) + len(batch) <= MAX_ROWS and len(seen) < MAX_ROWS)
            for row in batch:
                if kind == 'deal':
                    fill_id = (row.instrument.stock_code[-2:], row.execution_id)
                    if fill_id in fills:
                        require(fills[fill_id] == row)
                        continue
                    fills[fill_id] = row
                rows.append(_row(kind, row))
            token = reply.info.next_page_token if field else b''
            if not token:
                day = datetime.strptime(str(observed.trading_day), '%Y%m%d').date().isoformat()
                return dict(received_ms=time_ns() // 1_000_000, observed_ms=observed.observed_at_ms,
                            trading_day=day, rows=rows, received=monotonic())
            require(bool(batch) and token not in seen)
            seen.add(token)
            request.page_token = token

    def _refresh(self, scope, route, query, deadline):
        kind = query[0]
        error = None
        try:
            batch = self._batch(*query, route, deadline)
            with self.lock:
                if self.scope != scope:
                    return
                if self.day and batch['trading_day'] > self.day:
                    raise RouteChanged
        except self.market.grpc.RpcError as exc:
            error = exc.code().name
        except RouteChanged:
            error = 'FAILED_PRECONDITION'
        except TimeoutError:
            error = 'DEADLINE_EXCEEDED'
        except (ValueError, OverflowError, OSError):
            error = 'INVALID_OBSERVATION'
        with self.lock:
            if self.scope != scope:
                return
            self.pending.pop(kind, None)
            if error in ('FAILED_PRECONDITION', 'PERMISSION_DENIED', 'UNAUTHENTICATED'):
                self._clear()
            elif error:
                self.errors[kind] = error, monotonic() + .5
            else:
                self.revision += 1
                self.errors.pop(kind, None)
                self.batches[kind] = batch

    def _schedule(self, scope, route, query, deadline):
        """持锁调用。冷启动核实交易日和正常查询共用同一项在途请求。"""
        kind = query[0]
        if kind not in self.pending and self.errors.get(kind, ('', 0))[1] <= monotonic():
            self.pending[kind] = self.pool.submit(self._refresh, scope, route, query, deadline - ROUTE_RESERVE_SECONDS - 0.05)
        return self.pending.get(kind)

    def attribution_route(self, deadline):
        scope, route, day = self._route(deadline)
        if day:
            return scope, route, day
        # 首次查询前 Proxy 尚未观察到券商交易日，不能用本机日期补齐。
        with self.lock:
            if scope != self.scope:
                raise RouteChanged
            future = None if self.day else self._schedule(scope, route, QUERIES[0], deadline)
        if future:
            wait([future], timeout=max(0, deadline - monotonic() - ROUTE_RESERVE_SECONDS))
        return self._route(deadline, scope)

    def observe(self, deadline, *, started_at=None):
        if started_at is None:
            started_at = monotonic()
        try:
            scope, route, day = self._route(deadline)
            required = []
            warming = []
            checked_expired = set()
            with self.lock:
                if self.scope != scope:
                    raise RouteChanged
                now = monotonic()
                for query in QUERIES:
                    kind = query[0]
                    batch = self.batches.get(kind)
                    age = now - batch['received'] if batch and day else float('inf')
                    if age < CACHE_SECONDS - REFRESH_AHEAD_SECONDS:
                        continue
                    if age >= 10:
                        self.batches.pop(kind, None)
                        checked_expired.add(kind)
                    future = self._schedule(scope, route, query, deadline)
                    if age >= 10 and future:
                        required.append(future)
                    elif age < CACHE_SECONDS and future:
                        warming.append(future)
            if warming and not required:
                wait(warming, timeout=max(0, min(REFRESH_WAIT_SECONDS, deadline - monotonic() - ROUTE_RESERVE_SECONDS)))
            if required:
                wait(required, timeout=max(0, deadline - monotonic() - ROUTE_RESERVE_SECONDS))
            waited = bool(required or warming)
            # 慢分项返回前，其他分项可能刚跨过有效期。用本轮剩余预算等其刷新。
            while monotonic() < deadline - ROUTE_RESERVE_SECONDS:
                overdue = []
                with self.lock:
                    if self.scope != scope:
                        raise RouteChanged
                    now = monotonic()
                    for query in QUERIES:
                        kind = query[0]
                        batch = self.batches.get(kind)
                        if kind in checked_expired or (batch and now - batch['received'] < 10):
                            continue
                        checked_expired.add(kind)
                        future = self._schedule(scope, route, query, deadline)
                        if future:
                            overdue.append(future)
                if not overdue:
                    break
                wait(overdue, timeout=max(0, deadline - monotonic() - ROUTE_RESERVE_SECONDS))
                waited = True
            if waited:
                if self._route(deadline, scope)[0] != scope:
                    raise RouteChanged
            with self.lock:
                if self.scope != scope:
                    raise RouteChanged
                # 计龄与服务端耗时取同一时点，后续投影、序列化和传输仍由浏览器扣除。
                measured_at = monotonic()
                groups = {}
                for kind in DATATYPES:
                    batch = self.batches.get(kind)
                    age = measured_at - batch['received'] if batch else float('inf')
                    if age >= 10 or not self.day or batch['trading_day'] > self.day:
                        groups[kind] = dict(error=self.errors.get(kind, ('DEADLINE_EXCEEDED',))[0])
                    else:
                        groups[kind] = dict(batch, valid_for_ms=int((10-age)*1000),
                                            freshness='fresh' if age < CACHE_SECONDS else 'stale')
                history_scope = self.history_scope
                frame = dict(scope=scope, environment=route[2], revision=max(1, self.revision),
                             published_ms=time_ns() // 1_000_000, groups=groups)
            view = project_account_view(frame, reason='QMT Proxy 账户暂不可用', runtime_state='ready')
            view._history_scope = history_scope
            view.server_elapsed_ms = int((measured_at - started_at) * 1000)
            return view
        except (ValueError, TimeoutError):
            return project_account_view(reason='账户来源暂未确认，请稍后刷新', runtime_state='starting')
