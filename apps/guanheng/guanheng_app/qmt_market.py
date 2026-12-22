"""观衡独立的 QMT 只读行情连接，只使用快照及已闭合 K 线。"""
from collections import deque
from datetime import date, datetime, time, timedelta, timezone
import json
from math import isfinite
from pathlib import Path
import re
import sys
from threading import Lock
from time import monotonic, sleep, time as epoch_time

from .contracts.market import (
    MINUTE_SESSION_ROWS, MarketChartBundle, MarketChartCandle, MarketChartMinuteWindow, MarketChartQmtProxySource,
    SHANGHAI_TIME_ZONE as SH,
)
from .native_chart import _calendar_projection, utc_now

QUOTE_FRESH_SECONDS = 15
_PROFILE_TTL_SECONDS = 30.0
DAILY = ('1d', '1w', '1mo')
ERRORS = {
    'PERMISSION_DENIED': 'QMT Proxy 拒绝当前行情客户端，请核对客户端证书与配对授权',
    'UNAUTHENTICATED': 'QMT Proxy 行情客户端鉴权失败',
    'DEADLINE_EXCEEDED': 'QMT Proxy 行情查询超时',
    'FAILED_PRECONDITION': 'QMT 当前配对未提供请求的行情或交易日范围',
    'INVALID_ARGUMENT': 'QMT Proxy 拒绝了行情查询参数',
    'RESOURCE_EXHAUSTED': 'QMT Proxy 行情查询暂时繁忙',
}

def instant(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def midnight(day):
    return datetime.combine(day, time.min, SH)


def to_ms(stamp):
    return int(stamp.timestamp() * 1000)


def date_number(value):
    return datetime.strptime(str(value), '%Y%m%d').date()


def empty_chart(symbol, period, reason, *, minute_window=None, native_source=None):
    daily = period in DAILY
    return MarketChartBundle(
        schema_version='1.8' if period in ('1w', '1mo') else '1.6' if daily else '1.4',
        symbol=symbol, period=period, source_kind='qmt_proxy',
        source_period='1d' if daily else period, source_bar_count=0,
        data_available=False, missing_reason=reason, derived=period in ('1w', '1mo'),
        minute_window=minute_window, native_source=native_source)


def protocol_directory(pair, stubs):
    """优先使用显式生成的公开协议桩，同机部署可复用配对的 sdk。"""
    if not stubs and not pair:
        return None
    return Path(stubs) if stubs else Path(pair) / 'sdk'


def market_metadata(directory, stubs, capabilities):
    if stubs and not capabilities:
        return Path(stubs).resolve(strict=True), None
    if capabilities:
        if not stubs:
            raise ValueError('QMT market requires both client stubs and capabilities')
        sdk = protocol_directory(directory, stubs)
        profile = json.loads(Path(capabilities).read_bytes())
        if set(profile) != {'operations', 'calendar_coverage'}:
            raise ValueError('QMT market capabilities must contain only public fields')
    elif directory:
        pair = Path(directory).resolve(strict=True)
        sdk = protocol_directory(directory, stubs)
        profile = json.loads((pair / 'proxy.json').read_bytes())['channel']['profile']
    else:
        raise ValueError('QMT market client metadata is missing')
    return sdk.resolve(strict=True), profile


class QmtMarket:
    """Web 生命周期拥有一个可重连的 mTLS 连接。所有查询复用请求原截止。"""

    def __init__(self, directory, client_config, *, stubs="", capabilities=""):
        import grpc

        sdk, profile = market_metadata(directory, stubs, capabilities)
        # 协议桩由部署者从公开 proto 生成。
        if str(sdk) not in sys.path:
            sys.path.append(str(sdk))
        from qmt.proxy.v1 import history_pb2, history_pb2_grpc, market_pb2, market_pb2_grpc
        from qmt.proxy.v1 import reference_pb2, reference_pb2_grpc

        self.dynamic = profile is None
        self.history_supported = self.snapshot_supported = False
        self.coverage = {}
        self._profile_lock = Lock()
        self._profile_until = 0.0 if profile is None else float('inf')
        if profile is not None:
            self._set_profile(profile['operations'], profile['calendar_coverage'])
        config_path = Path(client_config).resolve(strict=True)
        config = json.loads(config_path.read_bytes())
        timeout_ms = config['timeout_ms']
        if type(timeout_ms) is not int or timeout_ms < 1:
            raise ValueError('invalid QMT client timeout')
        self.timeout = timeout_ms / 1000
        self.grpc = grpc
        self.history_pb, self.market_pb = history_pb2, market_pb2
        self.reference_pb = reference_pb2
        credentials = grpc.ssl_channel_credentials(*(
            (config_path.parent / config[key]).read_bytes() for key in ('ca_file', 'key_file', 'cert_file')))
        self.channel = grpc.secure_channel(config['endpoint'], credentials)
        self.history = history_pb2_grpc.HistoryServiceStub(self.channel)
        self.market = market_pb2_grpc.MarketDataServiceStub(self.channel)
        self.reference = reference_pb2_grpc.ReferenceDataServiceStub(self.channel)

    def _set_profile(self, operations, bounds):
        coverage = {k: tuple(map(date_number, v)) for k, v in bounds.items() if k in ('SH', 'SZ')}
        if any(first > last for first, last in coverage.values()):
            raise ValueError('invalid QMT calendar window')
        self.coverage = coverage
        self.history_supported = 'QueryBars' in operations and 'GetTradingDays' in operations
        self.snapshot_supported = 'GetSnapshot' in operations

    def runtime(self, deadline):
        from time import time_ns
        before_ms = time_ns() // 1_000_000
        info = self.reference.GetRuntimeInfo(self.reference_pb.RuntimeInfoRequest(),
                                             timeout=min(4.0, self.remaining(deadline)))
        if info.api_version != 2 or info.role != 'business' or not info.process_generation:
            raise ValueError('需要业务 QMT Proxy v2')
        if not before_ms - 2000 <= info.server_time_ms <= time_ns() // 1_000_000 + 2000:
            raise ValueError('Proxy 时钟偏差超过 2 秒，请先同步时间')
        if info.HasField('account') and info.account.writes_enabled:
            raise ValueError('观衡 Web 只接受只读连接')
        if self.dynamic:
            self._set_profile(info.operations, {k: (v.first_day, v.last_day)
                                               for k, v in info.calendar_coverage.items()})
            self._profile_until = monotonic() + _PROFILE_TTL_SECONDS
        return info

    def _ensure_profile(self, deadline):
        if not getattr(self, 'dynamic', False):
            return
        if self.coverage and monotonic() < getattr(self, '_profile_until', 0.0):
            return
        lock = getattr(self, '_profile_lock', None)
        if lock is None:
            self.runtime(deadline)
            return
        with lock:
            if self.coverage and monotonic() < getattr(self, '_profile_until', 0.0):
                return
            self.runtime(deadline)

    def _call_with_unavailable_retry(self, fn, deadline):
        delays = (0.5, 1.0, 1.5, 2.0)
        for attempt in range(len(delays) + 1):
            try:
                return fn()
            except self.grpc.RpcError as error:
                if (error.code() != self.grpc.StatusCode.UNAVAILABLE
                        or attempt >= len(delays)
                        or deadline - monotonic() <= delays[attempt] + 1.5):
                    raise
                sleep(delays[attempt])

    def close(self):
        self.channel.close()

    def remaining(self, deadline):
        seconds = min(self.timeout, deadline - monotonic())
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def error(self, error):
        if isinstance(error, self.grpc.RpcError):
            return ERRORS.get(error.code().name, 'QMT Proxy 行情暂不可用')
        if isinstance(error, TimeoutError):
            return 'QMT Proxy 行情查询超时'
        return 'QMT Proxy 返回的行情格式无效'

    def status(self, deadline):
        reachable = False
        probe = self.grpc.channel_ready_future(self.channel)
        try:
            probe.result(timeout=self.remaining(deadline))
            if self.dynamic:
                self.runtime(deadline)
            reachable = True
        except (self.grpc.FutureTimeoutError, self.grpc.RpcError, ValueError, TimeoutError):
            pass
        finally:
            probe.cancel()
        return dict(state='responding' if reachable else 'unavailable', source='QMT',
                    history_supported=self.history_supported if reachable else None,
                    snapshot_supported=self.snapshot_supported if reachable else None,
                    reason=('QMT Proxy 行情连接已建立，数据可用性以实际查询为准' if reachable else
                            'QMT Proxy 行情连接暂不可用'))

    def snapshots(self, symbols, deadline) -> dict[str, dict]:
        """批量只读获取沪深证券最新快照（保留收盘后行情，供分账估值与现价展示）。"""
        codes = [s for s in dict.fromkeys(symbols) if isinstance(s, str) and s and not s.endswith('.BJ')]
        if not codes:
            return {}
        if getattr(self, 'dynamic', False):
            try:
                self._ensure_profile(deadline)
            except (self.grpc.RpcError, ValueError, TimeoutError):
                return {}
        if not self.snapshot_supported:
            return {}
        try:
            request = self.market_pb.GetSnapshotRequest(
                instruments=[dict(stock_code=symbol) for symbol in codes]
            )
            response = self.market.GetSnapshot(request, timeout=self.remaining(deadline))
        except (self.grpc.RpcError, TimeoutError, ValueError, OverflowError, OSError):
            return {}
        output: dict[str, dict] = {}
        wanted = set(codes)
        for tick in response.ticks:
            code = tick.instrument.stock_code
            if code not in wanted or not isfinite(tick.last) or tick.last <= 0:
                continue
            observed_at = None
            trading_day = None
            try:
                if tick.time_ms > 0:
                    stamp = instant(tick.time_ms)
                    observed_at = stamp.isoformat()
                if tick.trading_day > 0:
                    date_number(tick.trading_day)
                    trading_day = int(tick.trading_day)
            except (ValueError, OverflowError, OSError):
                continue
            output[code] = dict(
                last_price=float(tick.last),
                trading_day=trading_day,
                observed_at=observed_at,
                previous_close=float(tick.previous_close) if isfinite(tick.previous_close) and tick.previous_close > 0 else None,
            )
        return output

    def daily_closes_batch(self, symbols, first_date, deadline) -> dict[str, dict[int, float]]:
        """批量只读获取多只沪深证券的日线收盘价（单次 QueryBarsBatch，每批最多 16 只）。"""
        codes = [s for s in dict.fromkeys(symbols) if isinstance(s, str) and s and not s.endswith('.BJ')]
        if not codes or first_date is None:
            return {}
        if getattr(self, 'dynamic', False):
            try:
                self._ensure_profile(deadline)
            except (self.grpc.RpcError, ValueError, TimeoutError):
                return {}
        if not self.history_supported:
            return {}
        pb = self.history_pb
        if not hasattr(self.history, 'QueryBarsBatch') or not hasattr(pb, 'QueryBarsBatchRequest'):
            return {}
        now = utc_now()
        today_ms = to_ms(midnight(now.astimezone(SH).date()))
        output: dict[str, dict[int, float]] = {}
        # 按交易所覆盖边界计算统一时间窗口，最多 16 只一批。
        floors = [self.coverage[c[-2:]][0] for c in codes if c[-2:] in self.coverage]
        ceilings = [self.coverage[c[-2:]][1] for c in codes if c[-2:] in self.coverage]
        if not floors or not ceilings:
            return {}
        start_day = max(min(floors), first_date)
        end_dt = min(now, midnight(max(ceilings) + timedelta(days=1)))
        if end_dt <= midnight(start_day):
            return {}
        lo, hi = to_ms(midnight(start_day)), to_ms(end_dt)
        valid_codes = [c for c in codes if c[-2:] in self.coverage]
        for offset in range(0, len(valid_codes), 16):
            chunk = valid_codes[offset:offset + 16]
            request = pb.QueryBarsBatchRequest(
                instruments=[dict(stock_code=c) for c in chunk],
                period=pb.BAR_PERIOD_DAY,
                adjustment=pb.ADJUSTMENT_RAW,
                range=dict(start_ms=lo, end_ms=hi),
                page_size=512,
            )
            try:
                try:
                    page = self.history.QueryBarsBatch(request, timeout=self.remaining(deadline))
                except self.grpc.RpcError as error:
                    if (
                        error.code() != self.grpc.StatusCode.FAILED_PRECONDITION
                        or not lo < today_ms < request.range.end_ms
                    ):
                        raise
                    request.range.end_ms = today_ms
                    page = self.history.QueryBarsBatch(request, timeout=self.remaining(deadline))
                seen_tokens: set[bytes] = set()
                while True:
                    for item in page.results:
                        code = item.instrument.stock_code
                        sym_map = output.setdefault(code, {})
                        for bar in item.bars:
                            if not isfinite(bar.close) or bar.close <= 0:
                                continue
                            d_num = int(datetime.fromtimestamp(bar.time, timezone.utc).astimezone(SH).strftime('%Y%m%d'))
                            sym_map[d_num] = float(bar.close)
                    token = page.info.next_page_token
                    if not token:
                        break
                    if token in seen_tokens:
                        break
                    seen_tokens.add(token)
                    request.page_token = token
                    page = self.history.QueryBarsBatch(request, timeout=self.remaining(deadline))
            except (self.grpc.RpcError, TimeoutError, ValueError, OverflowError, OSError):
                continue
        return {k: v for k, v in output.items() if v}

    def quote(self, symbol, deadline):
        result = dict(schema_version='1.0', symbol=symbol, quote=None,
                      data_available=False, missing_reason='QMT 暂无此证券的行情快照')
        if symbol.endswith('.BJ'):
            return dict(result, missing_reason='当前 QMT Proxy 行情支持沪深证券')
        if getattr(self, 'dynamic', False):
            try:
                self._ensure_profile(deadline)
            except (self.grpc.RpcError, ValueError, TimeoutError) as error:
                return dict(result, missing_reason=self.error(error))
        if not self.snapshot_supported:
            return dict(result, missing_reason='当前 QMT 配对未启用报价快照')
        try:
            request = self.market_pb.GetSnapshotRequest(instruments=[dict(stock_code=symbol)])
            response = self._call_with_unavailable_retry(
                lambda: self.market.GetSnapshot(request, timeout=self.remaining(deadline)),
                deadline,
            )
            if not response.ticks:
                return result
            tick, = response.ticks
            if tick.instrument.stock_code != symbol or not isfinite(tick.last) or tick.last <= 0:
                raise ValueError('invalid snapshot')
            stamp = instant(tick.time_ms)
            trading_day = date_number(tick.trading_day)
            age = epoch_time() - stamp.timestamp()
            if tick.time_ms <= 0 or age < 0 or stamp.astimezone(SH).date() != trading_day:
                raise ValueError('invalid snapshot source clock')
            def price(side):
                if not side.levels:
                    return None
                value = side.levels[0].price
                if not isfinite(value) or value <= 0:
                    raise ValueError('invalid level price')
                return value
            prices = {key: getattr(tick, key) for key in ('open', 'high', 'low', 'previous_close')}
            prices = {key: value if isfinite(value) and value > 0 else None for key, value in prices.items()}
            stale = age > QUOTE_FRESH_SECONDS
            return dict(result, data_available=True, missing_reason=None, quote=dict(
                schema_version='1.0', symbol=symbol, source='qmt_proxy', captured_at=stamp.isoformat(),
                exchange_timestamp=stamp.isoformat(), trading_date=trading_day.isoformat(), last_price=tick.last,
                bid_price_1=price(tick.bids), ask_price_1=price(tick.asks), market_phase='unknown',
                stale=stale, freshness_state='expired' if stale else 'verified', age_seconds=round(age, 3),
                fresh_for_seconds=QUOTE_FRESH_SECONDS,
                volume=tick.volume, **prices))
        except (self.grpc.RpcError, TimeoutError, ValueError, OverflowError, OSError) as error:
            return dict(result, missing_reason=self.error(error))

    def _recent_trading_days(self, exchange, floor, last, today, count, deadline):
        """按交易日历决定窗口，停牌或缺失的 K 线不会把更早日期挤进来。"""
        days = []
        while last >= floor and len(days) < count:
            first = max(floor, last - timedelta(days=2 * count + 13))
            request = self.reference_pb.TradingDaysRequest(
                exchange=exchange, first_day=int(first.strftime('%Y%m%d')), last_day=int(last.strftime('%Y%m%d')))
            try:
                page = self.reference.GetTradingDays(request, timeout=self.remaining(deadline))
            except self.grpc.RpcError as error:
                if error.code() != self.grpc.StatusCode.FAILED_PRECONDITION or last != today or last == floor:
                    raise
                last -= timedelta(days=1)
                continue
            dates = [date_number(day) for day in page.days]
            if dates != sorted(set(dates)) or any(not first <= day <= last for day in dates):
                raise ValueError('invalid QMT trading calendar')
            days[:0] = dates
            last = first - timedelta(days=1)
        return days[-count:], len(days) > count or last >= floor

    def chart(self, symbol, period, limit, before, deadline, *, daily_limit=None, years=None,
              calendar_days=None, calendar_months=None, from_date=None, archive_bounds=False,
              trading_days=None):
        if symbol.endswith('.BJ'):
            return empty_chart(symbol, period, '当前 QMT Proxy 历史支持沪深证券')
        if getattr(self, 'dynamic', False):
            try:
                self._ensure_profile(deadline)
            except (self.grpc.RpcError, ValueError, TimeoutError) as error:
                return empty_chart(symbol, period, self.error(error))
        if not self.history_supported or symbol[-2:] not in self.coverage:
            return empty_chart(symbol, period, '当前 QMT 配对未启用历史 K 线读取')
        daily = period in DAILY
        source_period = '1d' if daily else period
        floor, ceiling = self.coverage[symbol[-2:]]
        now = utc_now()
        end = min(now, before + timedelta(milliseconds=1) if before and before < now else now,
                  midnight(ceiling + timedelta(days=1)))
        if end <= midnight(floor):
            return empty_chart(symbol, period, '日期超出 QMT 配对的交易日历范围')
        last = (end - timedelta(milliseconds=1)).astimezone(SH).date()
        minute_window = None
        if trading_days is not None:
            try:
                days, has_earlier_days = self._recent_trading_days(
                    symbol[-2:], floor, last, now.astimezone(SH).date(), trading_days, deadline)
            except (self.grpc.RpcError, TimeoutError, ValueError, OverflowError, OSError) as error:
                return empty_chart(symbol, period, self.error(error))
            if not days:
                return empty_chart(symbol, period, '所选区间内没有 QMT 交易日')
            first, last = days[0], days[-1]
            end = min(end, midnight(last + timedelta(days=1)))
            limit = trading_days * MINUTE_SESSION_ROWS[period]
            previous_before = midnight(first) - timedelta(milliseconds=1) if has_earlier_days else None
            minute_window = MarketChartMinuteWindow(
                first_day=first, last_day=last, previous_before=previous_before)
        if period == '1w':
            samples = min(2000, daily_limit or (limit * 5 + 5))
        elif period == '1mo':
            samples = min(2000, daily_limit or (limit * 23 + 23))
        else:
            samples = limit
        if minute_window is not None:
            first = minute_window.first_day
        elif archive_bounds:
            first = floor
        elif from_date is not None:
            first = max(floor, from_date)
        else:
            if years is not None:
                days = years * 366
            elif calendar_days is not None:
                days = calendar_days
            elif calendar_months is not None:
                days = calendar_months * 31
            elif daily:
                days = samples * 2 + 14
            else:
                days = (samples // MINUTE_SESSION_ROWS[period] + 1) * 2 + 7
            first = last - timedelta(days=min((last-floor).days, days-1))
        if first > last:
            return empty_chart(symbol, period, '起始日期超出本次行情范围')
        pb = self.history_pb
        wire_period = {'1m': pb.BAR_PERIOD_MINUTE, '5m': pb.BAR_PERIOD_MINUTE_5,
                       '1d': pb.BAR_PERIOD_DAY}[source_period]
        lo, hi = to_ms(midnight(first)), to_ms(end)
        # 原日期查询仅限制显示条数。累计只保留图表消费的尾部，仍检查全部页的身份。
        tail = deque(maxlen=(2000 if years or calendar_days or calendar_months or from_date else samples))
        request = pb.QueryBarsRequest(period=wire_period, adjustment=pb.ADJUSTMENT_RAW,
            query=dict(instrument=dict(stock_code=symbol), range=dict(start_ms=lo, end_ms=hi), page_size=512))
        try:
            page, partial = self._first_history_page(request, to_ms(midnight(now.astimezone(SH).date())), deadline)
            hi = request.query.range.end_ms
            version, earliest, previous = None, None, lo - 1
            seen_tokens = set()
            while True:
                info = page.info
                if (not re.fullmatch(r'[a-f0-9]{64}', info.source_version)
                        or version is not None and version != info.source_version):
                    raise ValueError('history version changed')
                version = info.source_version
                for row in page.bars:
                    stamp_ms = row.time * 1000
                    if not previous < stamp_ms < hi:
                        raise ValueError('unexpected history time')
                    previous = stamp_ms
                    stamp = datetime.fromtimestamp(row.time, timezone.utc)
                    if daily and stamp.astimezone(SH).time() != time.min:
                        raise ValueError('unexpected daily bar label')
                    earliest = earliest or stamp
                    tail.append(MarketChartCandle(occurred_at=stamp, open=row.open, high=row.high,
                                                low=row.low, close=row.close, volume=row.volume))
                token = info.next_page_token
                if not token:
                    break
                if not page.bars or token in seen_tokens:
                    raise ValueError('bad history page cursor')
                seen_tokens.add(token)
                request.query.page_token = token
                page = self.history.QueryBars(request, timeout=self.remaining(deadline))
        except (self.grpc.RpcError, TimeoutError, ValueError, OverflowError, OSError) as error:
            return empty_chart(symbol, period, self.error(error))
        native_source = MarketChartQmtProxySource(
            dataset_version=version, content_id=version, coverage='Partial' if partial or not tail else 'Scanned',
            source_minute_boundary='unknown' if daily else 'right',
            chart_minute_boundary='source_date' if daily else 'source_label',
            timestamp_semantics='source_date' if daily else 'source_label')
        if not tail:
            return empty_chart(symbol, period, '所选区间暂无 QMT 已缓存 K 线', minute_window=minute_window,
                               native_source=native_source if minute_window is not None else None)
        candles = list(tail)
        if years is not None:
            from .native_chart import _calendar_year_cutoff
            cutoff = _calendar_year_cutoff(candles[-1].occurred_at.astimezone(SH).date(), min(years, candles[-1].occurred_at.astimezone(SH).year - 1))
            candles = [bar for bar in candles if bar.occurred_at.astimezone(SH).date() >= cutoff]
        elif calendar_days is not None or calendar_months is not None:
            from .native_chart import _calendar_date_cutoff
            cutoff = _calendar_date_cutoff(candles[-1].occurred_at.astimezone(SH).date(), calendar_days, calendar_months)
            candles = [bar for bar in candles if bar.occurred_at.astimezone(SH).date() >= cutoff]
        count, first_source = len(candles), None
        if period in ('1w', '1mo'):
            candles, count, first_source = _calendar_projection(candles, period, limit)
        else:
            candles = candles[-limit:]
            count = len(candles)
        return MarketChartBundle(
            symbol=symbol, period=period, source_kind='qmt_proxy', source_period=source_period,
            schema_version='1.8' if period in ('1w', '1mo') else '1.6' if daily else '1.4',
            candles=candles, as_of=candles[-1].occurred_at, data_available=True, source_bar_count=count,
            derived=period in ('1w', '1mo'), first_source_at=first_source,
            archive_window=dict(from_at=earliest, to_at=candles[-1].occurred_at) if archive_bounds else None,
            minute_window=minute_window, native_source=native_source)

    def _first_history_page(self, request, today_ms, deadline):
        """当日尚未进入 Agent 的日历时，仍可查询当日以前的已闭合历史。"""
        try:
            return self._call_with_unavailable_retry(
                lambda: self.history.QueryBars(request, timeout=self.remaining(deadline)),
                deadline,
            ), False
        except self.grpc.RpcError as error:
            bounds = request.query.range
            if (error.code() != self.grpc.StatusCode.FAILED_PRECONDITION
                    or not bounds.start_ms < today_ms < bounds.end_ms):
                raise
        bounds.end_ms = today_ms
        return self._call_with_unavailable_retry(
            lambda: self.history.QueryBars(request, timeout=self.remaining(deadline)),
            deadline,
        ), True
