"""复用行情连接查询账户，并将查询结果转换为观衡账户视图。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
from threading import Lock
from time import monotonic, time_ns
from uuid import UUID, uuid4

from .account_projection import DATATYPES, FIELD_MAP, integer, require, unknown
from .contracts.account import AccountField, AccountGroupV3, AccountOverviewV3, AccountRow, ProxyAccountSource
from .published_json import read_published

# 允许采集器错过一轮和遇到完整查询截止，避免长期显示停止前的数据为本轮结果。
MAX_AGE_SECONDS = 45
REQUEST_SECONDS = 10
CACHE_SECONDS = 3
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
        require(published <= now)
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
            require(received <= published and len(batch['rows']) <= MAX_ROWS)
            allowed = FIELD_MAP[kind].keys() | ({'market_value'} if kind == 'account' else
                                                {'direction'} if kind == 'position' else set())
            rows = [AccountRow(identity=row['identity'], fields={
                key: unknown() if row['fields'].get(key) is None else
                AccountField(availability='present', value=row['fields'][key]) for key in sorted(allowed)
            }) for row in batch['rows']]
            groups[kind] = AccountGroupV3(datatype=kind, status='complete', rows=rows, source=source,
                                          received_at=received.isoformat(), published_at=published.isoformat(),
                                          revision=frame['revision'])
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
            ('frozen_cash', 'frozen_cash'), ('market_value', 'market_value'))}
        require(fields['total_asset'] is not None or fields['available'] is not None)
        return dict(identity={}, fields=fields)

    match = re.fullmatch(r'([0-9]{6})\.(SH|SZ)', row.instrument.stock_code)
    require(match is not None)
    code, exchange = match.groups()
    identity = dict(m_strInstrumentID=code, m_strExchangeID=exchange)
    if kind == 'position':
        sellable = _optional(row, 'sellable_quantity')
        require(sellable is None or sellable <= row.quantity)
        fields = dict(quantity=row.quantity, sellable=sellable, direction='多头',
                      yesterday=_optional(row, 'yesterday_quantity'), frozen=_optional(row, 'frozen_quantity'))
    else:
        identity['m_strOrderSysID'] = row.broker_order_id
        side = {1: 48, 2: 49}.get(row.side)
        if kind == 'order':
            fields = dict(side=side, quantity=row.ordered_quantity, filled=row.filled_quantity,
                          price=_optional(row, 'limit_price', _amount), state=_optional(row, 'source_order_status'))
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
    """按 Proxy 进程代与路由代复用短时缓存。所有连接由行情客户端关闭。"""

    def __init__(self, market, pair):
        from qmt.proxy.v1 import accounts_pb2, accounts_pb2_grpc

        self.market = market
        self.pb = accounts_pb2
        self.stub = accounts_pb2_grpc.AccountQueryServiceStub(market.channel)
        pair = Path(pair).resolve(strict=True)
        profile = json.loads((pair / 'proxy.json').read_bytes())
        binding = profile['channel']['profile']['trade_binding']
        self.binding = binding['binding_id']
        self.source = profile['source_id']
        self.counter_environment = binding['account_environment']
        require(bool(self.binding and self.source) and self.counter_environment in ('simulation', 'live'))
        self.control = pair / '.manager'
        self.lock = Lock()
        self.route = self.cached = None
        self.scope = None
        self.revision = 0
        self.expires = 0

    def _route(self):
        route = json.loads((self.control / 'trade_route.json').read_bytes())
        mode, epoch = route['mode'], route['route_epoch']
        if route['switch_state'] != 'committed':
            raise RouteChanged
        process = json.loads((self.control / 'process.json').read_bytes())
        generation = process['generation']
        if (mode not in ('local_paper', 'qmt_counter') or type(epoch) is not int or epoch < 1
                or process['state'] != 'ready' or process.get('trade_route') != mode
                or not isinstance(generation, str) or str(UUID(generation)) != generation
                or (self.control / ('stop-' + generation)).is_file()):
            raise RouteChanged
        return mode, epoch, generation

    def _batch(self, kind, method, field, route, environment, deadline):
        request_type = self.pb.AccountListRequest if field else self.pb.AccountRequest
        request = request_type(binding_id=self.binding)
        options = {'metadata': (('x-qmt-paper-only', '1'),)} if route[0] == 'local_paper' else {}
        rows, seen, observation = [], set(), None
        while True:
            reply = getattr(self.stub, method)(request, timeout=self.market.remaining(deadline), **options)
            observed = reply.info.observation if field else reply.observation
            if (observed.account_environment != environment or observed.route_epoch != route[1]
                    or observed.binding_id != self.binding or observed.source_id != self.source):
                raise RouteChanged
            require(0 < observed.observed_at_ms <= time_ns() // 1_000_000
                    and (observation is None or observation == observed))
            observation = observed
            batch = getattr(reply, field) if field else (reply,)
            require(len(rows) + len(batch) <= MAX_ROWS)
            rows.extend(_row(kind, row) for row in batch)
            token = reply.info.next_page_token if field else b''
            if not token:
                raw_day = str(observed.trading_day)
                require(len(raw_day) == 8)
                day = datetime.strptime(raw_day, '%Y%m%d').date().isoformat()
                return dict(received_ms=observed.observed_at_ms, trading_day=day, rows=rows)
            require(bool(batch) and token not in seen)
            seen.add(token)
            request.page_token = token

    def observe(self, deadline):
        def unavailable(reason):
            return project_account_view(reason=reason, runtime_state='starting')

        # 同时刷新账户页时，让出共用读池，避免排队占满行情读取线程。
        if not self.lock.acquire(timeout=min(.1, max(0, deadline - monotonic() - .05))):
            return unavailable('QMT Proxy 账户查询暂时繁忙')
        try:
            route = self._route()
            if route != self.route:
                self.route, self.scope = route, uuid4().hex
                self.cached = None
            if self.cached is not None and monotonic() < self.expires:
                return self.cached
            self.cached = None
            environment = 'simulation' if route[0] == 'local_paper' else self.counter_environment
            groups = {}
            for kind, method, field in QUERIES:
                try:
                    groups[kind] = self._batch(kind, method, field, route, environment, deadline - .05)
                except self.market.grpc.RpcError as error:
                    groups[kind] = dict(error=error.code().name)
                except RouteChanged:
                    raise
                except TimeoutError:
                    groups[kind] = dict(error='DEADLINE_EXCEEDED')
                except (ValueError, OverflowError, OSError):
                    groups[kind] = dict(error='INVALID_OBSERVATION')
            if self._route() != route:
                raise RouteChanged
            self.revision += 1
            frame = dict(scope=self.scope, environment=environment, revision=self.revision,
                         published_ms=time_ns() // 1_000_000, groups=groups)
            result = project_account_view(frame, reason='QMT Proxy 账户暂不可用', runtime_state='ready')
            if result.status == 'complete':
                self.cached, self.expires = result, monotonic() + CACHE_SECONDS
            return result
        except (OSError, KeyError, TypeError, ValueError):
            self.route = self.cached = None
            return unavailable('QMT Proxy 账户路由暂未确认，请稍后刷新')
        finally:
            self.lock.release()
