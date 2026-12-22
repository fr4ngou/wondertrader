"""原版 WT 的 CTA 实时与回测共用的沪深历史 K 线查询。"""
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import re
from time import monotonic

SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')
MAX_CLOSED_BATCH = 16
MAX_BATCH_ROWS = 10_000
MAX_BATCH_DAYS = {'1d': 731, '1m': 90, '5m': 366}
ROWS_PER_DAY = {'1m': 240, '5m': 48, '1d': 1}  # 估算传输量，不作为完整性校验。
PERIODS = {
    'd1': ('BAR_PERIOD_DAY', None),
    'm1': ('BAR_PERIOD_MINUTE', timedelta(minutes=1)),
    'm5': ('BAR_PERIOD_MINUTE_5', timedelta(minutes=5)),
}
ADJUSTMENTS = {
    'none': 'ADJUSTMENT_RAW',
    'front': 'ADJUSTMENT_FORWARD',
    'back': 'ADJUSTMENT_BACKWARD',
    'front_ratio': 'ADJUSTMENT_FORWARD_RATIO',
    'back_ratio': 'ADJUSTMENT_BACKWARD_RATIO',
}


@dataclass(frozen=True)
class Bar:
    time: datetime  # QMT 时间标签，以北京时间表示。
    open: float  # 开盘价。
    high: float  # 最高价。
    low: float  # 最低价。
    close: float  # 收盘价。
    volume: float  # 成交数量。
    amount: float  # 成交额。


@dataclass(frozen=True)
class HistoryResult:
    bars: tuple[Bar, ...]  # 已闭合 K 线，按时间升序。
    source: str  # wt 或 qmt，整段使用同一来源。
    complete: bool  # 查询是否成功结束，或调用方要求的交易日历、根数校验是否通过。
    gaps: tuple[tuple[int, int], ...] = ()  # 调用端按需核对的缺口，UTC 毫秒半开区间。


def qmt_code(code):
    match = re.fullmatch(r'(SSE|SZSE)\.(?:(?:ETF|STK)\.)?([0-9]{6})', code)
    if not match:
        raise ValueError('expected an unadjusted WT SSE/SZSE stock or ETF code')
    market, symbol = match.groups()
    return f"{symbol}.{'SH' if market == 'SSE' else 'SZ'}"


def day_number(day):
    return day.year * 10000 + day.month * 100 + day.day


def from_day(number):
    return datetime.strptime(str(number), '%Y%m%d').date()


def archive_windows(days, periods):
    """每段只保存日期下标和批宽，不为每只证券重复存日期。"""
    for period in periods:
        wire = {'m1': '1m', 'm5': '5m', 'd1': '1d'}[period]
        capacity = MAX_BATCH_ROWS // ROWS_PER_DAY[wire]
        offset = 0
        while offset < len(days):
            limit = from_day(days[offset]) + timedelta(days=MAX_BATCH_DAYS[wire])
            end = bisect_left(days, day_number(limit), offset, min(len(days), offset + capacity))
            yield period, offset, end, min(MAX_CLOSED_BATCH, capacity // (end - offset))
            offset = end


def archive_batches(symbols, days, periods, *, windows=None, checked=0):
    """从已检查的完整批次后续跑。"""
    if windows is None:
        windows = archive_windows(days, periods)
    for period, start, end, width in windows:
        size = (end - start) * len(symbols)
        if checked >= size:
            checked -= size
            continue
        if checked < 0 or checked % ((end - start) * width):
            raise ValueError('区间补数进度与批次不符，请重新提交')
        window = days[start:end]
        for i in range(checked // len(window), len(symbols), width):
            yield period, window, symbols[i:i + width]
        checked = 0
    if checked:
        raise ValueError('区间补数进度超出计划，请重新提交')


def shanghai(value):
    if value.utcoffset() is None:
        raise ValueError('history bounds must include a timezone')
    return value.astimezone(SHANGHAI)


def close_time(stamp, period):
    return stamp.replace(hour=15, minute=0, second=0, microsecond=0) if period == 'd1' else stamp


def milliseconds(value):
    return int(value.timestamp() * 1000)


def expected_recent(days, period, start, as_of, count=None):
    result = []
    delta = PERIODS[period][1]
    for number in reversed(days):
        midnight = datetime.combine(from_day(number), time(), SHANGHAI)
        slots = (0,) if delta is None else (
            slot for first, end in ((780, 900), (570, 690))
            for slot in range(end, first, -int(delta.total_seconds() // 60))
        )
        for minute in slots:
            value = midnight + timedelta(minutes=minute)
            if start <= value and close_time(value, period) <= as_of:
                result.append(value)
                if len(result) == count:
                    return result[::-1]
    return result[::-1]


def append_bars(rows, values, period, start, end, as_of):
    for value in values:
        stamp = datetime.fromtimestamp(value.time, SHANGHAI)
        if (not start <= stamp < end or close_time(stamp, period) > as_of
                or (rows and rows[-1].time >= stamp)):
            raise ValueError('QMT returned an invalid K-line timestamp')
        rows.append(Bar(stamp, value.open, value.high, value.low, value.close, value.volume, value.amount))


def missing_ranges(rows, expected, period, end):
    actual = {bar.time for bar in rows}
    step = PERIODS[period][1] or timedelta(days=1)
    gaps = []
    for stamp in expected:
        if stamp in actual:
            continue
        start_ms, end_ms = milliseconds(stamp), milliseconds(min(stamp + step, end))
        if gaps and gaps[-1][1] == start_ms:
            gaps[-1] = (gaps[-1][0], end_ms)
        else:
            gaps.append((start_ms, end_ms))
    return tuple(gaps)


BAR_METADATA = (('x-qmt-bars-wire', 'bars-protobuf-v2'),)


class HistoryProtocolError(ValueError):
    """不接受旧版、来源不明或跨段截止时刻变化的响应。"""


def _metadata(call, name):
    entries = getattr(call, 'trailing_metadata', lambda: ())() or ()
    values = [v for k, v in entries if k == name]
    if len(values) > 1:
        raise HistoryProtocolError('duplicate QMT metadata: ' + name)
    return values[0] if values else None


def history_error_code(error):
    return _metadata(error, 'x-qmt-error-code')


def _effective_cutoff(call, requested, locked):
    name, expected = BAR_METADATA[0]
    if _metadata(call, name) != expected:
        raise HistoryProtocolError('QMT K 线协议不匹配，请同步更新 SDK、Proxy 和 Agent')
    value = _metadata(call, 'x-qmt-as-of-ms')
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', value):
        raise HistoryProtocolError('invalid QMT history cutoff')
    cutoff = int(value)
    if cutoff >= 2**63 or (requested and cutoff > requested) or (locked is not None and cutoff != locked):
        raise HistoryProtocolError('QMT history cutoff changed')
    return cutoff


def bar_ranges(stub, pb, symbols, period, adjustment, start_ms, end_ms, as_of_ms, remaining, *, batch, retry=None):
    """同一逻辑查询共享首段的服务端闭合时刻和总超时，包括首次超限时的子请求。"""
    import grpc
    descriptor = getattr(pb, 'DESCRIPTOR', None)
    if descriptor is not None:
        responses = descriptor.message_types_by_name
        if 'QueryBarsResponse' not in responses or 'BarPage' in responses:
            raise HistoryProtocolError('QMT K 线协议桩过旧，请刷新配对并重启客户端')
    rpc = stub.QueryBarsBatch if batch else stub.QueryBars
    if not symbols or len(set(symbols)) != len(symbols) or (not batch and len(symbols) != 1):
        raise ValueError('expected distinct history instruments')
    wire = {pb.BAR_PERIOD_DAY: '1d', pb.BAR_PERIOD_MINUTE: '1m', pb.BAR_PERIOD_MINUTE_5: '5m'}[period]
    days = MAX_BATCH_DAYS[wire]
    cutoff = None

    def fetch(codes, lo, hi):
        nonlocal cutoff
        fields = dict(range=dict(start_ms=lo, end_ms=hi), period=period,
                      adjustment=adjustment, as_of_ms=cutoff or as_of_ms)
        if batch:
            req = pb.QueryBarsBatchRequest(instruments=[dict(stock_code=s) for s in codes], **fields)
        else:
            req = pb.QueryBarsRequest(instrument=dict(stock_code=codes[0]), **fields)
        def call():
            return rpc.with_call(req, timeout=remaining(), metadata=BAR_METADATA)

        try:
            reply, response_call = retry(call) if retry is not None else call()
        except grpc.RpcError as exc:
            reason = history_error_code(exc)
            if reason == 'BAR_PROTOCOL':
                raise HistoryProtocolError('QMT K 线协议不匹配，请同步更新 SDK、Proxy 和 Agent') from exc
            if exc.code() != grpc.StatusCode.RESOURCE_EXHAUSTED or reason != 'BAR_LIMIT':
                raise
            cutoff = _effective_cutoff(exc, as_of_ms, cutoff)
            if len(codes) > 1:
                middle = len(codes) // 2
                yield from fetch(codes[:middle], lo, hi)
                yield from fetch(codes[middle:], lo, hi)
            else:
                a = datetime.fromtimestamp(lo / 1000, SHANGHAI).date()
                b = datetime.fromtimestamp((hi - 1) / 1000, SHANGHAI).date()
                if a == b:
                    # 小帧配对连一天的分钟线也可能放不下。只在完整分钟边界拆分。
                    mid = max(lo // 60000 + 1, (lo + hi) // 120000) * 60000
                    if wire == '1d' or not lo < mid < hi:
                        raise
                else:
                    split = a + timedelta(days=((b - a).days + 1) // 2)
                    mid = milliseconds(datetime.combine(split, time(), SHANGHAI))
                yield from fetch(codes, lo, mid)
                yield from fetch(codes, mid, hi)
            return
        cutoff = _effective_cutoff(response_call, as_of_ms, cutoff)
        if batch:
            if [item.instrument.stock_code for item in reply.results] != list(codes):
                raise HistoryProtocolError('QMT batch instruments are incomplete or out of order')
            groups = [(item.instrument.stock_code, item.bars) for item in reply.results]
        else:
            groups = [(codes[0], reply.bars)]
        yield lo, hi, groups, cutoff

    lo = start_ms
    while lo < end_ms:
        midnight = datetime.fromtimestamp(lo / 1000, SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        hi = min(end_ms, milliseconds(midnight + timedelta(days=days)))
        for i in range(0, len(symbols), MAX_CLOSED_BATCH):
            yield from fetch(symbols[i:i+MAX_CLOSED_BATCH], lo, hi)
        lo = hi


def single_bar_chunks(stub, pb, symbol, period, adjustment, lo, hi, cutoff, remaining, *, retry=None):
    for left, right, items, effective in bar_ranges(stub, pb, [symbol], period, adjustment, lo, hi, cutoff,
                                                    remaining, batch=False, retry=retry):
        yield left, right, items[0][1], effective


class HistoryDeadline(TimeoutError):
    pass


def history_budget(seconds):
    deadline = monotonic() + seconds

    def remaining():
        left = deadline - monotonic()
        if left <= 0:
            raise HistoryDeadline('QMT history deadline exceeded')
        return left
    return remaining


class HistorySource:
    def __init__(self, sdk):
        self.sdk = sdk
        self.suspensions_supported = True

    def query_daily_suspensions(self, code, first_day, last_day):
        """读取单只证券实际返回的日线停牌标记，以日期索引。"""
        import grpc
        from qmt.proxy.v1 import history_pb2 as pb

        rpc = getattr(self.sdk.history, 'QueryDailySuspensions', None)
        if not self.suspensions_supported or rpc is None:
            return {}
        request = pb.QueryDailySuspensionsRequest(first_day=first_day, last_day=last_day,
                                                  instrument={'stock_code': qmt_code(code)})
        try:
            reply = rpc(request, timeout=self.sdk.timeout)
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
            self.suspensions_supported = False
            return {}
        result = {}
        previous = first_day - 1
        for row in reply.days:
            if not previous < row.trading_day <= last_day:
                raise ValueError('QMT returned invalid daily suspension dates')
            result[row.trading_day] = row.suspended
            previous = row.trading_day
        return result

    def query_closed_batch(self, codes, period, day):
        """盘后读取已闭合 K 线。"""
        start = datetime.combine(from_day(day), time.min, SHANGHAI)
        end = start + timedelta(days=1)
        return self.query_batch(codes, period, start, end, as_of=end)

    def query_batch(self, codes, period, start, end, *, as_of=None, adjustment='none'):
        """批量读取同周期的 K 线，按传入的 WT 证券代码返回实际数据。"""
        from qmt.proxy.v1 import history_pb2 as pb

        codes = tuple(codes)
        start, end = map(shanghai, (start, end))
        if start >= end:
            raise ValueError('history start must precede end')
        symbols = [qmt_code(code) for code in codes]
        requested = milliseconds(shanghai(as_of)) if as_of is not None else 0
        full = {symbol: [] for symbol in symbols}
        for lo, hi, results, cutoff in bar_ranges(
                self.sdk.history, pb, symbols, getattr(pb, PERIODS[period][0]), getattr(pb, ADJUSTMENTS[adjustment]),
                milliseconds(start), milliseconds(end), requested, history_budget(self.sdk.timeout), batch=True):
            for symbol, bars in results:
                append_bars(full[symbol], bars, period, max(start, datetime.fromtimestamp(lo/1000, SHANGHAI)),
                            datetime.fromtimestamp(hi/1000, SHANGHAI), datetime.fromtimestamp(cutoff/1000, SHANGHAI))
        return {code: HistoryResult(tuple(full[symbol]), 'qmt', True) for code, symbol in zip(codes, symbols)}

    def trading_days(self, exchange, first, last):
        from qmt.proxy.v1 import reference_pb2 as ref

        page = self.sdk.reference.GetTradingDays(
            ref.TradingDaysRequest(exchange=exchange, first_day=first, last_day=last), timeout=self.sdk.timeout)
        days = list(page.days)
        if days != sorted(set(days)) or any(not first <= day <= last for day in days):
            raise ValueError('QMT returned an invalid trading calendar')
        return days

    def query(self, code, period, start, end, *, as_of=None, adjustment='none', verify=False):
        """拉取实际 K 线。严格加载器可按交易日历单独核对请求窗口。"""
        from qmt.proxy.v1 import history_pb2 as pb

        start, end = map(shanghai, (start, end))
        symbol = qmt_code(code)
        if start >= end:
            raise ValueError('history start must precede end')
        # 已知策略时钟时先缩小查询范围。实时查询由首段响应确定截止时间。
        requested = 0
        if as_of is not None:
            as_of = shanghai(as_of)
            requested = milliseconds(as_of)
            if period == 'd1':
                final_start = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
                if as_of.hour < 15:
                    final_start -= timedelta(days=1)
            else:
                final_start = as_of
            end = min(end, final_start + timedelta(milliseconds=1))
            if start >= end:
                return HistoryResult((), 'qmt', True)
        rows = []
        for lo, hi, bars, effective in single_bar_chunks(
                self.sdk.history, pb, symbol, getattr(pb, PERIODS[period][0]), getattr(pb, ADJUSTMENTS[adjustment]),
                milliseconds(start), milliseconds(end), requested, history_budget(self.sdk.timeout)):
            as_of = datetime.fromtimestamp(effective / 1000, SHANGHAI)
            append_bars(rows, bars, period, max(start, datetime.fromtimestamp(lo/1000, SHANGHAI)),
                        datetime.fromtimestamp(hi/1000, SHANGHAI), as_of)
        gaps = ()
        if verify:
            days = self.trading_days(symbol[-2:], day_number(start), day_number(end - timedelta(milliseconds=1)))
            expected = (stamp for stamp in expected_recent(days, period, start, as_of) if stamp < end)
            gaps = missing_ranges(rows, expected, period, end)
        return HistoryResult(tuple(rows), 'qmt', not gaps, gaps)

    def get_bars(self, context, code, period, count, *, history_start, as_of=None):
        """WT 优先，根数不足时向 QMT 重查整段，保留原生策略的时钟。"""
        if count <= 0:
            raise ValueError('bar count must be positive')
        hhmm = context.stra_get_time()
        clock = datetime.combine(from_day(context.stra_get_date()), time(hhmm // 100, hhmm % 100), SHANGHAI)
        as_of = clock if as_of is None else min(clock, shanghai(as_of))
        history_start = shanghai(history_start)
        if history_start >= as_of:
            return HistoryResult((), 'qmt', False)
        symbol = qmt_code(code)
        delta = PERIODS[period][1]
        existing = context.stra_get_bars(code, period, count)
        rows = []
        if existing is not None:
            for row, label in zip(existing.ndarray, existing.bartimes):
                if delta is None:
                    stamp = datetime.combine(from_day(int(label)), time(), SHANGHAI)
                else:
                    stamp = datetime.strptime(str(label), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)
                if history_start <= stamp and close_time(stamp, period) <= as_of:
                    rows.append(Bar(stamp, float(row['open']), float(row['high']), float(row['low']),
                                    float(row['close']), float(row['volume']), float(row['turnover'])))
        days = self.trading_days(symbol[-2:], day_number(history_start), day_number(as_of))
        target = expected_recent(days, period, history_start, as_of, count)
        if len(target) == count and [bar.time for bar in rows] == target:
            return HistoryResult(tuple(rows), 'wt', True)
        if not target:
            return HistoryResult((), 'qmt', False)
        end = target[-1] + timedelta(milliseconds=1)
        result = self.query(code, period, target[0], end, as_of=as_of)
        complete = result.complete and len(target) == count and [bar.time for bar in result.bars] == target
        gaps = missing_ranges(result.bars, target, period, end)
        return HistoryResult(result.bars, result.source, complete, gaps)
