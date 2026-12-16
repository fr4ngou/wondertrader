"""原版 WT 的 CTA 实时与回测共用的沪深历史 K 线查询。"""
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import re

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
    complete: bool  # 请求范围或根数是否完整。
    source_version: str | None = None  # QMT 本次冻结分页的来源版本。
    gaps: tuple[tuple[int, int], ...] = ()  # QMT 报告的缺口，UTC 毫秒半开区间。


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


class HistorySource:
    def __init__(self, sdk):
        self.sdk = sdk
        self.batch_supported = True
        self.suspensions_supported = True

    def query_daily_suspensions(self, codes, first_day, last_day):
        """按 WT 代码和交易日返回 True（停牌）、False（未停牌）或 None（未知）。"""
        import grpc
        from qmt.proxy.v1 import history_pb2 as pb

        rpc = getattr(self.sdk.history, 'QueryDailySuspensions', None)
        if not self.suspensions_supported or rpc is None:
            return {}
        codes = tuple(codes)
        symbols = [qmt_code(code) for code in codes]
        request = pb.QueryDailySuspensionsRequest(first_day=first_day, last_day=last_day,
                                                  instruments=[{'stock_code': code} for code in symbols])
        try:
            reply = rpc(request, timeout=self.sdk.timeout)
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
            self.suspensions_supported = False
            return {}
        if [item.instrument.stock_code for item in reply.results] != symbols:
            raise ValueError('QMT suspension results do not match requested instruments')
        flags = {pb.DAILY_SUSPENSION_UNKNOWN: None, pb.DAILY_SUSPENSION_NOT_SUSPENDED: False,
                 pb.DAILY_SUSPENSION_SUSPENDED: True}
        result = {}
        for code, item in zip(codes, reply.results):
            by_day = {}
            result[code] = by_day
            if item.error_code:
                continue
            for row in item.days:
                if (not first_day <= row.trading_day <= last_day or row.trading_day in by_day
                        or row.status not in flags):
                    raise ValueError('QMT returned invalid daily suspension status')
                by_day[row.trading_day] = flags[row.status]
        return result

    def query_closed_batch(self, codes, period, day):
        """盘后只读缓存。返回 None 表示当前配对尚未支持批量查询。"""
        start = datetime.combine(from_day(day), time.min, SHANGHAI)
        end = start + timedelta(days=1)
        return self.query_batch(codes, period, start, end, as_of=end)

    def query_batch(self, codes, period, start, end, *, as_of=None, adjustment='none'):
        """批量读取同周期的缓存 K 线，按传入的 WT 证券代码返回覆盖与数据。"""
        import grpc
        from qmt.proxy.v1 import history_pb2 as pb

        rpc = getattr(self.sdk.history, 'QueryBarsBatch', None)
        if not self.batch_supported or rpc is None:
            return None
        codes = tuple(codes)
        start, end = map(shanghai, (start, end))
        cutoff = shanghai(as_of) if as_of is not None else datetime.now(SHANGHAI)
        if start >= end:
            raise ValueError('history start must precede end')
        symbols = [qmt_code(code) for code in codes]
        lower, upper = milliseconds(start), milliseconds(end)
        request = pb.QueryBarsBatchRequest(range=dict(start_ms=lower, end_ms=upper),
                                         period=getattr(pb, PERIODS[period][0]),
                                         adjustment=getattr(pb, ADJUSTMENTS[adjustment]), as_of_ms=milliseconds(cutoff))
        for symbol in symbols:
            request.instruments.add(stock_code=symbol)
        try:
            reply = rpc(request, timeout=self.sdk.timeout)
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
            self.batch_supported = False
            return None
        if [item.instrument.stock_code for item in reply.results] != symbols:
            raise ValueError('QMT batch result does not match requested instruments')
        results = {}
        for code, item in zip(codes, reply.results):
            if item.WhichOneof('result') == 'error_code' and item.error_code == 'DATA_LOSS':
                results[code] = HistoryResult((), 'qmt', False)
                continue
            if not item.HasField('page'):
                raise ValueError('QMT batch result has no coverage or error')
            info = item.page.info
            gaps = tuple((gap.start_ms, gap.end_ms) for gap in info.gaps)
            if (not info.source_version or info.next_page_token
                    or (info.scanned.start_ms, info.scanned.end_ms) != (lower, upper)
                    or any(not lower <= left < right <= upper for left, right in gaps)):
                raise ValueError('QMT returned invalid batch history coverage')
            rows = []
            append_bars(rows, item.page.bars, period, start, end, cutoff)
            results[code] = HistoryResult(tuple(rows), 'qmt', not gaps, info.source_version, gaps)
        return results

    def query(self, code, period, start, end, *, as_of, adjustment='none'):
        """拉取半开窗口中的已闭合 K 线，同次请求所有页共用一个来源版本。"""
        from qmt.proxy.v1 import history_pb2 as pb

        start, end, as_of = map(shanghai, (start, end, as_of))
        symbol = qmt_code(code)
        if start >= end:
            raise ValueError('history start must precede end')
        # 分钟线按 QMT 闭合标签筛选。日线的日期标签要等收盘才可使用。
        if period == 'd1':
            final_start = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
            if as_of.hour < 15:
                final_start -= timedelta(days=1)
        else:
            final_start = as_of
        end = min(end, final_start + timedelta(milliseconds=1))
        if start >= end:
            return HistoryResult((), 'qmt', True)
        request = pb.QueryBarsRequest(period=getattr(pb, PERIODS[period][0]),
                                      adjustment=getattr(pb, ADJUSTMENTS[adjustment]))
        request.query.instrument.stock_code = symbol
        request.query.range.start_ms = milliseconds(start)
        request.query.range.end_ms = milliseconds(end)
        rows, gaps, tokens = [], set(), set()
        version = None
        scanned_through = request.query.range.start_ms
        while True:
            page = self.sdk.history.QueryBars(request, timeout=self.sdk.timeout)
            info = page.info
            if not info.source_version or (version is not None and version != info.source_version):
                raise ValueError('QMT source version changed during history pagination')
            version = info.source_version
            scanned = info.scanned
            if not (request.query.range.start_ms <= scanned.start_ms <= scanned_through
                    < scanned.end_ms <= request.query.range.end_ms):
                raise ValueError('QMT returned discontinuous history coverage')
            scanned_through = scanned.end_ms
            gaps.update((gap.start_ms, gap.end_ms) for gap in info.gaps)
            append_bars(rows, page.bars, period, start, end, as_of)
            token = info.next_page_token
            if not token:
                if scanned_through != request.query.range.end_ms:
                    raise ValueError('QMT history coverage ended before the requested boundary')
                return HistoryResult(tuple(rows), 'qmt', not gaps, version, tuple(sorted(gaps)))
            if token in tokens:
                raise ValueError('QMT history pagination repeated a token')
            tokens.add(token)
            request.query.page_token = token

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
        from qmt.proxy.v1 import reference_pb2 as ref

        calendar = self.sdk.reference.GetTradingDays(ref.TradingDaysRequest(
            exchange=symbol[-2:], first_day=day_number(history_start.date()), last_day=day_number(as_of.date())),
            timeout=self.sdk.timeout)
        days = list(calendar.days)
        if days != sorted(set(days)) or any(
                not day_number(history_start.date()) <= day <= day_number(as_of.date()) for day in days):
            raise ValueError('QMT returned an invalid trading calendar')
        target = expected_recent(days, period, history_start, as_of, count)
        if len(target) == count and [bar.time for bar in rows] == target:
            return HistoryResult(tuple(rows), 'wt', True)
        if not target:
            return HistoryResult((), 'qmt', False)
        result = self.query(code, period, target[0], target[-1] + timedelta(milliseconds=1), as_of=as_of)
        complete = result.complete and len(target) == count and [bar.time for bar in result.bars] == target
        return HistoryResult(result.bars, result.source, complete, result.source_version, result.gaps)
