"""SDK 认证、冻结分页和真实 SHM 读取。RPC 截止时间贯穿所有源调用。"""
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps

import grpc
from cryptography import x509
from google.protobuf.json_format import ParseDict, ParseError
from qmt.proxy.v1 import history_pb2 as hist
from qmt.proxy.v1 import reference_pb2 as ref
from history.bars import BAR_METADATA, MAX_BATCH_DAYS, MAX_CLOSED_BATCH, from_day
from proxy.activity import Activity
from proxy.collection_profile import STOCK_OR_ETF, collection_symbols
from proxy.identity import registered
from shm.channel import SourceError, SourceQueueFull, history_cancel_hook

SH = timezone(timedelta(hours=8))
PERIODS = {hist.BAR_PERIOD_DAY: '1d', hist.BAR_PERIOD_MINUTE: '1m', hist.BAR_PERIOD_MINUTE_5: '5m'}
ADJUST = {hist.ADJUSTMENT_RAW:'none', hist.ADJUSTMENT_FORWARD:'front', hist.ADJUSTMENT_BACKWARD:'back',
          hist.ADJUSTMENT_FORWARD_RATIO:'front_ratio', hist.ADJUSTMENT_BACKWARD_RATIO:'back_ratio'}


def rpc(fn):
    @wraps(fn)
    def run(self, req, ctx):
        try:
            principal = self.principal(ctx)
            self.activity.record(principal['client_id'])
            token = history_cancel_hook.set(getattr(ctx, 'add_callback', None))
            try:
                result = fn(self, req, ctx, principal)
            finally:
                history_cancel_hook.reset(token)
            self.activity.record(principal['client_id'], fn.__name__)
            return result
        except SourceQueueFull:
            ctx.set_trailing_metadata((('x-qmt-error-code', 'QUEUE_FULL'),))
            ctx.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, 'QMT channel queue full')
        except SourceError as err:
            if err.code in ('CALENDAR_RANGE', 'CALENDAR_START', 'BAR_CLOCK_SKEW'):
                ctx.set_trailing_metadata((('x-qmt-error-code', err.code),))
                ctx.abort(grpc.StatusCode.FAILED_PRECONDITION, err.code)
            if err.code == 'BAR_LIMIT':
                ctx.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, 'BAR_LIMIT')
            ctx.abort(getattr(grpc.StatusCode, err.code, grpc.StatusCode.UNKNOWN), err.code)
        except (ValueError, OverflowError):
            ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, 'invalid request')
    return run


def check(ok, code='INVALID_ARGUMENT'):
    if not ok:
        raise SourceError(code)


def business_day(ms):
    return int(datetime.fromtimestamp(ms / 1000, SH).strftime('%Y%m%d'))


class Pages:
    """令牌绑定主体、请求及冻结响应；过期或被逐出的令牌要求重新首读。"""
    def __init__(self, maximum, ttl):
        self.limit, self.ttl = maximum, ttl
        self.lock = threading.Lock()
        self.cache = {}

    def read(self, token, key):
        with self.lock:
            value = self.cache.get(token)
            check(value and value[0] > time.monotonic(), 'OUT_OF_RANGE')
            check(value[1] == key, 'PERMISSION_DENIED')
            return value[2:]

    def retain(self, key, data, offset):
        with self.lock:
            now = time.monotonic()
            self.cache = {k:v for k,v in self.cache.items() if v[0] > now}
            if len(self.cache) >= self.limit:
                self.cache.pop(next(iter(self.cache)))
            token = secrets.token_bytes(32)
            self.cache[token] = now + self.ttl, key, data, offset
            return token


class Services:
    def __init__(self, channel, cfg):
        self.channel, self.cfg = channel, cfg
        self.process_generation = str(uuid.uuid4())
        self.observed_day = None
        profile = cfg.get('channel', {}).get('profile', {})
        self.collection_symbols = collection_symbols(profile)
        self.catalog_lock = threading.Lock()
        self.catalog = None  # (SHM 代次与上海日期，目录版本，已核验的证券集合)
        self.activity = Activity()
        self.credential_expiry = {}  # 每个已登记 UUID 的当前证书截止；授权及撤销每次另查。
        self.ca_expiry = None        # 本实例握手使用的配对 CA，运行代内固定。
        self.pages = Pages(cfg['max_page_tokens'], cfg['page_ttl_seconds'])
        self.catalog_pages = Pages(min(16, cfg['max_page_tokens']), cfg['page_ttl_seconds'])

    def principal(self, ctx):
        certs = ctx.auth_context().get('x509_pem_cert', ())
        check(len(certs) == 1, 'UNAUTHENTICATED')
        fp = hashlib.sha256(certs[0].strip()).hexdigest()
        pair = getattr(self, 'pair_directory', None)
        principal = registered(pair, fp, self.cfg['clients'].get(fp))
        check(principal is not None, 'PERMISSION_DENIED')
        # TLS 握手只检查建连瞬间；长流在每次授权时也要遵守证书链的有效期。
        ident = principal['client_id']
        cached = self.credential_expiry.get(ident)
        if cached is None or cached[0] != fp:
            deadline = x509.load_pem_x509_certificate(certs[0]).not_valid_after_utc.timestamp()
            if pair is not None:
                if self.ca_expiry is None:
                    self.ca_expiry = x509.load_pem_x509_certificate((pair/'ca.pem').read_bytes()).not_valid_after_utc.timestamp()
                deadline = min(deadline, self.ca_expiry)
            cached = self.credential_expiry[ident] = (fp,deadline)
        check(time.time() < cached[1], 'UNAUTHENTICATED')
        return principal

    def deadline(self, ctx):
        budget = ctx.time_remaining()
        return time.monotonic() + min(self.cfg['rpc_timeout_seconds'],
                                      budget if budget is not None else self.cfg['rpc_timeout_seconds'])

    @rpc
    def GetRuntimeInfo(self, req, ctx, principal):
        from proxy import trade_mode
        from proxy.paper_config import TRADE_OPS

        profile = self.cfg['channel']['profile']
        binding = getattr(self, 'trade_binding', {}).get('binding_id')
        allowed = bool(binding and binding in principal.get('bindings', ()))
        operations = set(profile.get('operations', ()))
        if not allowed:
            operations -= TRADE_OPS
        writable = False
        if allowed and not trade_mode.unavailable_reason(self.trade_profile):
            if self.route_managed:
                writable = principal.get('writes_enabled') is True
            else:
                with self.trade_lock:
                    writable = trade_mode.enabled(self.trade_db, self.cfg['source_id'])
        if not writable:
            operations -= {'PlaceLimitOrder', 'CancelOrder'}
        operations.discard('PrepareHistory')  # 旧配对配置可继续加载。
        now = time.time_ns() // 1_000_000
        event = getattr(self.channel, 'ready', None)
        info = ref.RuntimeInfo(
            api_version=2, proxy_build='qmt-proxy/2', capabilities=['runtime_info', 'bound_commands'],
            role='business' if self.collection_symbols is None else 'collection',
            source_id=self.cfg['source_id'], process_generation=self.runtime_generation,
            server_time_ms=now, agent_ready=bool(event and event.is_set()),
            operations=sorted(operations))
        if 'ListInstruments' in operations:
            info.capabilities.append('list_instruments')
            catalog = self.catalog
            if catalog and catalog[0] == self._catalog_epoch():
                info.instrument_version = catalog[1]
        info.calendar_version = self.cfg.get('runtime_calendar', {}).get('version', self.cfg.get('calendar_version', ''))
        for exchange, (first, last) in profile.get('calendar_coverage', {}).items():
            info.calendar_coverage[exchange].first_day = first
            info.calendar_coverage[exchange].last_day = last
        if allowed:
            view = info.account
            view.binding_id = binding
            view.active_trade_route = self.effective_trade_mode
            view.account_environment = self.effective_account_environment
            view.route_epoch = self.route_epoch
            view.paper_ledger_generation = self.ledger_generation
            view.route_committed = self._route_write_committed()
            view.writes_enabled = writable
            if self.effective_trade_mode == "local_paper" and getattr(self, "paper", None):
                rules = self.paper.config
                view.paper_rules.CopyFrom(ref.PaperRules(
                    minimum_fee=rules["minimum_fee"], commission_bps=rules["commission_bps"],
                    sell_tax_bps=rules["sell_tax_bps"], t0_etfs=rules["t0_etfs"]))
            day = self.observed_day
            if day and day[0] == business_day(now):
                view.trading_day = day[1]
        return info

    @property
    def runtime_generation(self):
        return getattr(self, 'run_generation', None) or self.process_generation

    @rpc
    def GetInstrument(self, req, ctx, principal):
        result = self.channel.call('GetInstrument', {'stock_code': req.stock_code}, self.deadline(ctx))
        return ParseDict(result, ref.InstrumentDetails())

    def _catalog_epoch(self):
        return self.channel.generation, business_day(time.time_ns() // 1_000_000)

    def _read_catalog(self, deadline):
        """在同一 Agent 代次、上海日期和调用截止内读完，再一次性发布版本与授权集合。"""
        epoch = self._catalog_epoch()
        self.catalog = None
        rows, codes, total = [], [], None
        offset = 0
        while total is None or offset < total:
            try:
                chunk = self.channel.call('ListInstruments', {'offset': offset}, deadline)
            except SourceError as exc:
                logging.warning('ListInstruments Agent offset=%d error=%s', offset, exc.code)
                raise
            check(epoch == self._catalog_epoch(), 'ABORTED')
            check(isinstance(chunk, dict) and type(chunk.get('total')) is int, 'DATA_LOSS')
            if total is None:
                total = chunk['total']
            items = chunk.get('instruments')
            end = chunk.get('next_offset', offset + len(items) if isinstance(items, list) else None)
            check(total == chunk['total'] and 0 < total <= 20000 and isinstance(items, list)
                  and type(end) is int and offset < end <= min(offset + 256, total)
                  and len(items) <= end - offset, 'DATA_LOSS')
            offset = end
            for item in items:
                check(isinstance(item, dict), 'DATA_LOSS')
                try:
                    row = ParseDict(item, ref.InstrumentDetails())
                except (TypeError, ValueError, ParseError, OverflowError):
                    logging.warning('ListInstruments invalid instrument at offset=%d', len(rows))
                    raise SourceError('DATA_LOSS') from None
                code = row.instrument.stock_code
                match = STOCK_OR_ETF.fullmatch(code)
                if not match or match.lastgroup != row.product_type or (codes and code <= codes[-1]):
                    logging.warning('ListInstruments invalid symbol, product or order at offset=%d', len(rows))
                    raise SourceError('DATA_LOSS')
                codes.append(code)
                rows.append(row)
        check(rows, 'DATA_LOSS')
        snapshot = ref.InstrumentPage(instruments=rows)
        version = hashlib.sha256(snapshot.SerializeToString(deterministic=True)).hexdigest()
        check(epoch == self._catalog_epoch(), 'ABORTED')
        self.catalog = epoch, version, frozenset(codes)
        return version, rows

    def authorize_collection(self, selected, deadline):
        if self.collection_symbols is None:
            return
        if self.collection_symbols:
            check(selected <= self.collection_symbols, 'PERMISSION_DENIED')
            return
        check(all(STOCK_OR_ETF.fullmatch(code) for code in selected), 'PERMISSION_DENIED')
        check(self.catalog_lock.acquire(timeout=max(0., deadline-time.monotonic())), 'DEADLINE_EXCEEDED')
        try:
            if not self.catalog or self.catalog[0] != self._catalog_epoch() or not selected <= self.catalog[2]:
                self._read_catalog(deadline)
            check(selected <= self.catalog[2], 'PERMISSION_DENIED')
        finally:
            self.catalog_lock.release()

    @rpc
    def ListInstruments(self, req, ctx, principal):
        check('ListInstruments' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
        key = (principal['client_id'], req.page_size)
        if req.page_token:
            data, offset = self.catalog_pages.read(req.page_token, key)
        else:
            deadline = self.deadline(ctx)
            check(self.catalog_lock.acquire(timeout=max(0., deadline-time.monotonic())), 'DEADLINE_EXCEEDED')
            try:
                data, offset = self._read_catalog(deadline), 0
            finally:
                self.catalog_lock.release()
        version, rows = data
        stop = offset + min(req.page_size or self.cfg['page_size'], self.cfg['page_size'])
        page = ref.InstrumentPage(instruments=rows[offset:stop], instrument_version=version)
        if stop < len(rows):
            page.next_page_token = self.catalog_pages.retain(key, data, stop)
        return page

    def trading_days(self, args, deadline):
        check(args['first_day'] <= args['last_day'])
        calendar = self.cfg.get('runtime_calendar')
        if calendar:
            market = args['exchange']
            check(market in ('SH', 'SZ'))
            start, end = calendar['calendar_coverage'][market]
            check(start <= args['first_day'], 'CALENDAR_START')
            check(args['last_day'] <= end, 'CALENDAR_RANGE')
            args = dict(args, calendar=dict(version=calendar['version'], bounds=[start, end],
                        holidays=calendar['calendar_weekday_closures'][market]))
        return self.channel.call('GetTradingDays', args, deadline)

    @rpc
    def GetTradingDays(self, req, ctx, principal):
        args = dict(exchange=req.exchange, first_day=req.first_day, last_day=req.last_day)
        return ParseDict(self.trading_days(args, self.deadline(ctx)), ref.TradingDays())

    def bar_calendars(self, codes):
        calendar = self.cfg.get('runtime_calendar')
        if not calendar:
            return {}
        return {market: dict(version=calendar['version'], bounds=calendar['calendar_coverage'][market],
                             holidays=calendar['calendar_weekday_closures'][market])
                for market in {code[-2:] for code in codes}}

    def history(self, op, req, ctx, principal, page_type, field):
        query = req if op == 'QueryAdjustmentFactors' else req.query
        code, start, end = query.instrument.stock_code, query.range.start_ms, query.range.end_ms
        check(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) and 0 < start < end)
        size = query.page_size or self.cfg['page_size']
        size = min(size, self.cfg['page_size'])
        frozen = type(req)()
        frozen.CopyFrom(req)
        (frozen if op == 'QueryAdjustmentFactors' else frozen.query).ClearField('page_token')
        key = (principal['client_id'], op, frozen.SerializeToString(deterministic=True))
        if query.page_token:
            data, offset = self.pages.read(query.page_token, key)
        else:
            deadline = self.deadline(ctx)
            args = dict(code=code, start_ms=start, end_ms=end)
            rows = self.read_range(op, args, deadline)
            version = hashlib.sha256(json.dumps([self.cfg['source_id'], args, rows], sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
            logging.info("SHM %s %s [%d,%d) rows=%d version=%s", op, code, start, end, len(rows), version)
            data, offset = (rows, version), 0
        rows, version = data
        stop = min(offset + size, len(rows))
        page = page_type()
        page.info.source_version = version
        def timestamp(row):
            return (row['time_ms'] if field == 'ticks'
                    else int(datetime.strptime(str(row['effective_day']), '%Y%m%d').replace(tzinfo=SH).timestamp())*1000)

        page.info.scanned.start_ms = start if offset == 0 else timestamp(rows[offset])
        page.info.scanned.end_ms = (end if stop == len(rows)
                                    else min(end, max(timestamp(rows[stop]), timestamp(rows[stop-1])+1)))
        for row in rows[offset:stop]:
            ParseDict(row, getattr(page, field).add())
        if stop < len(rows):
            page.info.next_page_token = self.pages.retain(key, data, stop)
        return page

    def read_range(self, op, args, deadline):
        # SHM 单帧沿原部署预算；过大时按时间平分。单毫秒仍超出时明确报错。
        try:
            return self.channel.call(op, args, deadline)
        except SourceQueueFull:
            # 队列拥塞不代表历史回复过大；拆分只会放大排队请求。
            raise
        except SourceError as err:
            lo, hi = args['start_ms'], args['end_ms']
            if err.code != 'RESOURCE_EXHAUSTED' or hi - lo <= 1:
                raise
            mid = (lo + hi) // 2
            return self.read_range(op, dict(args, end_ms=mid), deadline) + self.read_range(op, dict(args,start_ms=mid), deadline)

    @rpc
    def QueryBars(self, req, ctx, principal):
        return self._bars(req, ctx, 'single', [req.instrument.stock_code])

    @rpc
    def QueryBarsBatch(self, req, ctx, principal):
        return self._bars(req, ctx, 'batch', [item.stock_code for item in req.instruments])

    def _bars(self, req, ctx, shape, codes):
        check('QueryBars' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
        if hasattr(self.channel, 'ready') and not self.channel.ready.is_set():
            ctx.abort(grpc.StatusCode.UNAVAILABLE, 'QMT Agent disconnected')
        name, expected = BAR_METADATA[0]
        if ([v for k, v in ctx.invocation_metadata() if k == name] != [expected]
                or not getattr(self.channel, 'history_wire', False)):
            ctx.set_trailing_metadata((('x-qmt-error-code', 'BAR_PROTOCOL'),))
            ctx.abort(grpc.StatusCode.FAILED_PRECONDITION, 'QMT bars protocol mismatch: update SDK, Proxy and Agent')
        observed_at = int(datetime.now(SH).timestamp() * 1000)
        check(1 <= len(codes) <= MAX_CLOSED_BATCH and len(set(codes)) == len(codes)
              and req.period in PERIODS and req.adjustment in ADJUST)
        check(all(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) for code in codes))
        start, end = req.range.start_ms, req.range.end_ms
        check(0 < start < end and req.as_of_ms >= 0)
        first, last = (datetime.fromtimestamp(stamp / 1000, SH).date() for stamp in (start, end - 1))
        period = PERIODS[req.period]
        check((last - first).days < MAX_BATCH_DAYS[period])
        if self.collection_symbols is not None:
            check(req.adjustment == hist.ADJUSTMENT_RAW)
        deadline = self.deadline(ctx)
        self.authorize_collection(set(codes), deadline)
        cutoff = min(req.as_of_ms or observed_at, observed_at)
        metadata = BAR_METADATA + (('x-qmt-as-of-ms', str(cutoff)),)
        args = dict(period=period, adjustment=ADJUST[req.adjustment], start_ms=start, end_ms=end,
                    as_of_ms=cutoff, calendars=self.bar_calendars(codes), codes=codes, bar_shape=shape)
        try:
            payload = self.channel.call('QueryBars', args, deadline)
        except SourceError as exc:
            if exc.code == 'BAR_LIMIT':
                ctx.set_trailing_metadata(metadata + (('x-qmt-error-code', 'BAR_LIMIT'),))
            raise
        check(isinstance(payload, dict) and payload.get('shape') == shape
              and isinstance(payload.get('protobuf'), bytes), 'DATA_LOSS')
        ctx.set_trailing_metadata(metadata)
        return payload['protobuf']

    @rpc
    def QueryDailySuspensions(self, req, ctx, principal):
        check('QueryBars' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
        code = req.instrument.stock_code
        first, last = req.first_day, req.last_day
        check(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) and 19900101 <= first <= last <= 21991231)
        check((from_day(last) - from_day(first)).days < MAX_BATCH_DAYS['1d'])
        deadline = self.deadline(ctx)
        self.authorize_collection({code}, deadline)
        rows = self.channel.call('QueryDailySuspensions', dict(code=code, first_day=first, last_day=last), deadline)
        check(isinstance(rows, list), 'DATA_LOSS')
        response = hist.QueryDailySuspensionsResponse()
        previous = first - 1
        for row in rows:
            check(isinstance(row, (list, tuple)) and len(row) == 2 and type(row[0]) is int
                  and previous < row[0] <= last and type(row[1]) is int and row[1] in (0, 1), 'DATA_LOSS')
            previous = row[0]
            response.days.add(trading_day=row[0], suspended=bool(row[1]))
        return response

    @rpc
    def QueryTicks(self, req, ctx, principal):
        return self.history('QueryTicks', req, ctx, principal, hist.TickPage, 'ticks')

    @rpc
    def QueryAdjustmentFactors(self, req, ctx, principal):
        if self.collection_symbols is not None:
            check('QueryAdjustmentFactors' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
            self.authorize_collection({req.instrument.stock_code}, self.deadline(ctx))
        return self.history('QueryAdjustmentFactors', req, ctx, principal, hist.AdjustmentFactorPage, 'factors')
