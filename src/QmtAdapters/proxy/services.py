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
from history.bars import MAX_BATCH_DAYS, MAX_BATCH_ROWS, MAX_CLOSED_BATCH, ROWS_PER_DAY, from_day
from proxy.activity import Activity
from proxy.collection_profile import STOCK_OR_ETF, collection_symbols
from proxy.identity import registered
from shm.channel import SourceError, SourceQueueFull

SH = timezone(timedelta(hours=8))
PERIODS = {hist.BAR_PERIOD_DAY: '1d', hist.BAR_PERIOD_MINUTE: '1m', hist.BAR_PERIOD_MINUTE_5: '5m'}
ADJUST = {hist.ADJUSTMENT_RAW:'none', hist.ADJUSTMENT_FORWARD:'front', hist.ADJUSTMENT_BACKWARD:'back',
          hist.ADJUSTMENT_FORWARD_RATIO:'front_ratio', hist.ADJUSTMENT_BACKWARD_RATIO:'back_ratio'}
BAR_COLUMNS = ('time_ms', 'open', 'high', 'low', 'close', 'volume', 'amount')


def rpc(fn):
    @wraps(fn)
    def run(self, req, ctx):
        try:
            principal = self.principal(ctx)
            self.activity.record(principal['client_id'])
            result = fn(self, req, ctx, principal)
            self.activity.record(principal['client_id'], fn.__name__)
            return result
        except SourceError as err:
            ctx.abort(getattr(grpc.StatusCode, err.code, grpc.StatusCode.UNKNOWN), err.code)
        except (ValueError, OverflowError):
            ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, 'invalid request')
    return run


def check(ok, code='INVALID_ARGUMENT'):
    if not ok:
        raise SourceError(code)


def business_day(ms):
    return int(datetime.fromtimestamp(ms / 1000, SH).strftime('%Y%m%d'))


def read_bar_series(packet, codes):
    check(isinstance(packet, dict) and 'columns' in packet, 'FAILED_PRECONDITION')
    columns = packet['columns']
    series = packet.get('bars')
    check(isinstance(columns, (list, tuple)) and tuple(columns) == BAR_COLUMNS
          and isinstance(series, dict) and series.keys() == set(codes), 'DATA_LOSS')
    result = {}
    for code, rows in series.items():
        if rows is None:
            result[code] = None
            continue
        check(isinstance(rows, list) and all(isinstance(row, (list, tuple)) and len(row) == len(columns)
              and type(row[0]) is int and row[0] > 0 and row[0] % 1000 == 0 for row in rows), 'DATA_LOSS')
        result[code] = [dict(zip(columns, row)) for row in rows]
    return result


def continuous_bars(rows, period):
    if period != '1d':
        # 先过滤开盘标签，再核对价格，避免空竞价占位行使有效分钟线一并失败。
        day_ms = 86400000
        opening_label_utc = (9 * 60 + 30 - 8 * 60) * 60000
        rows = [row for row in rows if row['time_ms'] % day_ms != opening_label_utc]
    for row in rows:
        opening, high, low, close = (row[key] for key in ('open', 'high', 'low', 'close'))
        check(0 < low <= min(opening, close) <= max(opening, close) <= high, 'DATA_LOSS')
    return rows


def scan_gaps(rows, days, period, start, end, *, as_of):
    """沪深连续竞价时段和闭合日线。停牌/无记录的预期时点保守标为缺口。"""
    actual = {bar['time_ms'] for bar in rows}
    intervals = []
    size = {'1d': 86400000, '1m': 60000, '5m': 300000}[period]
    close_offset = 15 * 3600000 if period == '1d' else 0
    for day in days:
        midnight = int(datetime.strptime(str(day), '%Y%m%d').replace(tzinfo=SH).timestamp()) * 1000
        slots = [midnight] if period == '1d' else (
            midnight + minute * 60000 for begin, finish in ((570,690),(780,900))
            for minute in range(begin + size // 60000, finish + 1, size // 60000))
        for ts in slots:
            if start <= ts < end and ts + close_offset <= as_of and ts not in actual:
                to = min(ts + size, end)
                if intervals and intervals[-1]['end_ms'] == ts:
                    intervals[-1]['end_ms'] = to
                else:
                    intervals.append(dict(start_ms=ts, end_ms=to))
    return intervals


def append_wire_bar(bars, row):
    values = row.copy()
    values['time'] = values.pop('time_ms') // 1000
    ParseDict(values, bars.add())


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
        self.collection_history = threading.Lock()  # 采集来源每次只推进一个历史查询。
        self.download_periods = (
            frozenset(profile.get('download_periods', []))
            if 'PrepareHistory' in profile.get('operations', []) else frozenset()
        )
        self.activity = Activity()
        self.credential_expiry = {}  # 每个已登记 UUID 的当前证书截止；授权及撤销每次另查。
        self.ca_expiry = None        # 本实例握手使用的配对 CA，运行代内固定。
        self.pages = Pages(cfg['max_page_tokens'], cfg['page_ttl_seconds'])
        self.catalog_pages = Pages(min(16, cfg['max_page_tokens']), cfg['page_ttl_seconds'])
        self.prepare_locks = [threading.Lock() for _ in range(cfg['workers'])]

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
        periods = sorted(self.download_periods) if principal.get('download') is True else []
        if not periods:
            operations.discard('PrepareHistory')
        now = time.time_ns() // 1_000_000
        event = getattr(self.channel, 'ready', None)
        info = ref.RuntimeInfo(
            api_version=2, proxy_build='qmt-proxy/2', capabilities=['runtime_info', 'bound_commands'],
            role='business' if self.collection_symbols is None else 'collection',
            source_id=self.cfg['source_id'], process_generation=self.runtime_generation,
            server_time_ms=now, agent_ready=bool(event and event.is_set()),
            operations=sorted(operations), download_enabled=bool(periods), download_periods=periods)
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
        calendar = self.cfg.get('runtime_calendar')
        if calendar:
            market = args['exchange']
            check(market in ('SH', 'SZ'))
            start, end = calendar['calendar_coverage'][market]
            check(start <= args['first_day'] <= args['last_day'] <= end, 'FAILED_PRECONDITION')
            args = dict(args, calendar=dict(version=calendar['version'], bounds=[start, end],
                        holidays=calendar['calendar_weekday_closures'][market]))
        return self.channel.call('GetTradingDays', args, deadline)

    @rpc
    def GetTradingDays(self, req, ctx, principal):
        args = dict(exchange=req.exchange, first_day=req.first_day, last_day=req.last_day)
        return ParseDict(self.trading_days(args, self.deadline(ctx)), ref.TradingDays())

    def history(self, op, req, ctx, principal, page_type, field):
        query = req if op == 'QueryAdjustmentFactors' else req.query
        code, start, end = query.instrument.stock_code, query.range.start_ms, query.range.end_ms
        check(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) and 0 < start < end)
        size = query.page_size or self.cfg['page_size']
        size = min(size, self.cfg['page_size'])
        if op == 'QueryBars':
            # 旧配对的协议桩可能仍识别补数标记，分页只绑定仍生效的字段。
            frozen = type(req)(query=query, period=req.period, adjustment=req.adjustment)
            frozen.query.DiscardUnknownFields()
        else:
            frozen = type(req)()
            frozen.CopyFrom(req)
        (frozen if op == 'QueryAdjustmentFactors' else frozen.query).ClearField('page_token')
        key = (principal['client_id'], op, frozen.SerializeToString(deterministic=True))
        if query.page_token:
            data, offset = self.pages.read(query.page_token, key)
        else:
            deadline = self.deadline(ctx)
            args = dict(code=code, start_ms=start, end_ms=end)
            gaps = []
            if op == 'QueryBars':
                check(req.period in PERIODS and req.adjustment in ADJUST)
                args.update(period=PERIODS[req.period], adjustment=ADJUST[req.adjustment])
                lock = self.prepare_locks[hash((code,req.period)) % len(self.prepare_locks)]
                check(lock.acquire(timeout=max(0., deadline-time.monotonic())), 'DEADLINE_EXCEEDED')
                try:
                    days = self.trading_days(dict(exchange=code[-2:], first_day=business_day(start),
                        last_day=business_day(end-1)), deadline)['days']
                    # 首次读取和补数回读使用相同的闭合时点，避免盘中把正在形成的 K 线当作缺口。
                    as_of = int(time.time() * 1000)
                    rows = continuous_bars(self.read_range(op, args, deadline), args['period'])
                    gaps = scan_gaps(rows, days, args['period'], start, end, as_of=as_of)
                    if gaps and principal.get('download') is True and args['period'] in self.download_periods:
                        download_start, download_end = gaps[0]['start_ms'], gaps[-1]['end_ms']
                        self.channel.call('PrepareHistory', dict(
                            args, start_ms=download_start, end_ms=download_end), deadline)
                        rows = continuous_bars(self.read_range(op, args, deadline), args['period'])
                        gaps = scan_gaps(rows, days, args['period'], start, end, as_of=as_of)
                finally:
                    lock.release()
            else:
                rows = self.read_range(op, args, deadline)
            version = hashlib.sha256(json.dumps([self.cfg['source_id'], args, rows, gaps], sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
            logging.info("SHM %s %s [%d,%d) rows=%d gaps=%d version=%s", op, code, start, end, len(rows), len(gaps), version)
            data, offset = (rows, gaps, version), 0
        rows, gaps, version = data
        stop = min(offset + size, len(rows))
        def timestamp(row):
            if field == 'factors':
                return int(datetime.strptime(str(row['effective_day']), '%Y%m%d').replace(tzinfo=SH).timestamp())*1000
            return row['time_ms']
        lo = start if offset == 0 else timestamp(rows[offset])
        hi = end if stop == len(rows) else min(end, max(timestamp(rows[stop]), timestamp(rows[stop-1])+1))
        page = page_type()
        page.info.source_version = version
        page.info.scanned.start_ms, page.info.scanned.end_ms = lo, hi
        for gap in gaps:
            a,b = max(lo, gap['start_ms']), min(hi, gap['end_ms'])
            if a < b:
                page.info.gaps.add(start_ms=a,end_ms=b)
        for row in rows[offset:stop]:
            if field == 'bars':
                append_wire_bar(page.bars, row)
            else:
                ParseDict(row, getattr(page, field).add())
        if stop < len(rows):
            page.info.next_page_token = self.pages.retain(key, data, stop)
        return page

    def read_range(self, op, args, deadline):
        # SHM 单帧沿原部署预算；过大时按时间平分。单毫秒仍超出时明确报错。
        try:
            reply = self.channel.call(op, args, deadline)
            if op == 'QueryBars':
                code = args['code']
                rows = read_bar_series(reply, [code])[code]
                check(rows is not None, 'DATA_LOSS')
                return rows
            return reply
        except SourceQueueFull:
            # 队列拥塞不代表历史回复过大；拆分只会放大排队请求。
            raise
        except SourceError as err:
            lo, hi = args['start_ms'], args['end_ms']
            if err.code != 'RESOURCE_EXHAUSTED' or hi - lo <= 1:
                raise
            mid = (lo + hi) // 2
            return self.read_range(op, dict(args, end_ms=mid), deadline) + self.read_range(op, dict(args,start_ms=mid), deadline)

    def _batch_bars(self, codes, args, deadline):
        try:
            rows = self.channel.call('QueryBars', dict(args, code=codes[0], codes=codes), deadline)
        except SourceError as error:
            if isinstance(error, SourceQueueFull) or error.code != 'RESOURCE_EXHAUSTED':
                raise
            if len(codes) == 1:
                first = datetime.fromtimestamp(args['start_ms'] / 1000, SH).date()
                last = datetime.fromtimestamp((args['end_ms'] - 1) / 1000, SH).date()
                if first >= last:
                    raise
                split = first + timedelta(days=((last - first).days + 1) // 2)
                mid = int(datetime(split.year, split.month, split.day, tzinfo=SH).timestamp()) * 1000
                left = self._batch_bars(codes, dict(args, end_ms=mid), deadline)[codes[0]]
                right = self._batch_bars(codes, dict(args, start_ms=mid), deadline)[codes[0]]
                return {codes[0]: None if left is None or right is None else left + right}
            middle = len(codes) // 2
            return (self._batch_bars(codes[:middle], args, deadline)
                    | self._batch_bars(codes[middle:], args, deadline))
        # 老 Agent 忽略 codes，只返回 code 那一只证券的列表。
        check(not isinstance(rows, list), 'UNIMPLEMENTED')
        return read_bar_series(rows, codes)

    @rpc
    def QueryBarsBatch(self, req, ctx, principal):
        check('QueryBars' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
        codes = [item.stock_code for item in req.instruments]
        check(1 <= len(codes) <= MAX_CLOSED_BATCH and len(set(codes)) == len(codes)
              and req.period in PERIODS and req.adjustment in ADJUST)
        check(all(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) for code in codes))
        start, end = req.range.start_ms, req.range.end_ms
        check(0 < start < end and req.as_of_ms >= 0)
        try:
            first, last = (datetime.fromtimestamp(stamp / 1000, SH).date() for stamp in (start, end - 1))
        except OSError as error:
            raise SourceError('INVALID_ARGUMENT') from error
        period = PERIODS[req.period]
        check((last - first).days < MAX_BATCH_DAYS[period])
        now = datetime.now(SH)
        observed_at = int(now.timestamp() * 1000)
        cutoff = min(req.as_of_ms or observed_at, observed_at)
        collection = self.collection_symbols is not None
        if collection:
            check(req.adjustment == hist.ADJUSTMENT_RAW)
            check(now.weekday() >= 5 or now.hour >= 15 or now.hour < 9, 'FAILED_PRECONDITION')
            check(self.collection_history.acquire(blocking=False), 'RESOURCE_EXHAUSTED')
        try:
            deadline = self.deadline(ctx)
            if collection:
                self.authorize_collection(set(codes), deadline)
            days = {exchange: self.trading_days(dict(exchange=exchange, first_day=business_day(start),
                    last_day=business_day(end-1)), deadline)['days'] for exchange in sorted({code[-2:] for code in codes})}
            check(sum(len(days[code[-2:]]) for code in codes) * ROWS_PER_DAY[period] <= MAX_BATCH_ROWS)
            args = dict(period=period, adjustment=ADJUST[req.adjustment], start_ms=start, end_ms=end)
            rows = self._batch_bars(codes, dict(args, as_of_ms=cutoff), deadline)
            response = hist.QueryBarsBatchResponse()
            for code in codes:
                item = response.results.add()
                item.instrument.stock_code = code
                try:
                    check(rows[code] is not None, 'DATA_LOSS')
                    values = continuous_bars(rows[code], args['period'])
                except SourceError as error:
                    item.error_code = error.code
                    continue
                gaps = scan_gaps(values, days[code[-2:]], args['period'], start, end, as_of=cutoff)
                info = item.page.info
                info.scanned.start_ms, info.scanned.end_ms = start, end
                info.source_version = hashlib.sha256(json.dumps(
                    [self.cfg['source_id'], dict(args, code=code), values, gaps],
                    sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
                for gap in gaps:
                    info.gaps.add(**gap)
                for row in values:
                    append_wire_bar(item.page.bars, row)
            logging.info("SHM QueryBarsBatch %s [%d,%d) symbols=%d", period, start, end, len(codes))
            return response
        finally:
            if collection:
                self.collection_history.release()

    @rpc
    def QueryDailySuspensions(self, req, ctx, principal):
        operations = self.cfg['channel']['profile']['operations']
        check('QueryBars' in operations and 'GetTradingDays' in operations, 'PERMISSION_DENIED')
        codes = [instrument.stock_code for instrument in req.instruments]
        check(1 <= len(codes) <= MAX_CLOSED_BATCH and len(set(codes)) == len(codes)
              and all(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code) for code in codes))
        first, last = req.first_day, req.last_day
        check(19900101 <= first <= last <= 21991231)
        check((from_day(last) - from_day(first)).days < MAX_BATCH_DAYS['1d'])
        now = datetime.now(SH)
        today = int(now.strftime('%Y%m%d'))
        collection = self.collection_symbols is not None
        if collection:
            check(now.weekday() >= 5 or now.hour >= 15 or now.hour < 9, 'FAILED_PRECONDITION')
            check(self.collection_history.acquire(blocking=False), 'RESOURCE_EXHAUSTED')
        try:
            deadline = self.deadline(ctx)
            if collection:
                self.authorize_collection(set(codes), deadline)
            days = {}
            closed_through = today if now.hour >= 15 else int((now.date() - timedelta(days=1)).strftime('%Y%m%d'))
            for exchange in sorted({code[-2:] for code in codes}):
                days[exchange] = self.trading_days(
                    dict(exchange=exchange, first_day=first, last_day=min(last, closed_through)), deadline
                )['days'] if first <= closed_through else []
            check(sum(len(days[code[-2:]]) for code in codes) <= MAX_BATCH_ROWS)
            last_closed = max((day for group in days.values() for day in group), default=None)
            if last_closed is None:
                source = {code: [] for code in codes}
            else:
                source = self.channel.call(
                    'QueryDailySuspensions', dict(codes=codes, first_day=first, last_day=last_closed), deadline)
                check(isinstance(source, dict) and source.keys() == set(codes), 'DATA_LOSS')
            response = hist.QueryDailySuspensionsResponse()
            for code in codes:
                instrument = response.results.add()
                instrument.instrument.stock_code = code
                rows = source[code]
                observed = {}
                if isinstance(rows, list):
                    for row in rows:
                        if (not isinstance(row, (list, tuple)) or len(row) != 2 or type(row[0]) is not int
                                or not first <= row[0] <= last_closed or row[0] in observed
                                or type(row[1]) is not int or row[1] not in (0, 1)):
                            break
                        observed[row[0]] = (hist.DAILY_SUSPENSION_SUSPENDED if row[1]
                                            else hist.DAILY_SUSPENSION_NOT_SUSPENDED)
                    else:
                        for day in days[code[-2:]]:
                            instrument.days.add(trading_day=day,
                                                status=observed.get(day, hist.DAILY_SUSPENSION_UNKNOWN))
                        continue
                instrument.error_code = 'DATA_LOSS'
            return response
        finally:
            if collection:
                self.collection_history.release()

    @rpc
    def QueryBars(self, req, ctx, principal):
        if self.collection_symbols is not None:
            check(req.adjustment == hist.ADJUSTMENT_RAW)
            code = req.query.instrument.stock_code
            check(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code), 'PERMISSION_DENIED')
            now = datetime.now(SH)
            check(now.weekday() >= 5 or now.hour >= 15 or now.hour < 9, 'FAILED_PRECONDITION')
            check(self.collection_history.acquire(blocking=False), 'RESOURCE_EXHAUSTED')
            try:
                self.authorize_collection({code}, self.deadline(ctx))
                return self.history('QueryBars', req, ctx, principal, hist.BarPage, 'bars')
            finally:
                self.collection_history.release()
        return self.history('QueryBars', req, ctx, principal, hist.BarPage, 'bars')

    @rpc
    def QueryTicks(self, req, ctx, principal):
        return self.history('QueryTicks', req, ctx, principal, hist.TickPage, 'ticks')

    @rpc
    def QueryAdjustmentFactors(self, req, ctx, principal):
        if self.collection_symbols is not None:
            check('QueryAdjustmentFactors' in self.cfg['channel']['profile']['operations'], 'PERMISSION_DENIED')
            day = datetime.now(SH)
            check(day.weekday() >= 5 or day.hour >= 15 or (day.hour, day.minute) < (9, 25),
                  'FAILED_PRECONDITION')
            self.authorize_collection({req.instrument.stock_code}, self.deadline(ctx))
        return self.history('QueryAdjustmentFactors', req, ctx, principal, hist.AdjustmentFactorPage, 'factors')
