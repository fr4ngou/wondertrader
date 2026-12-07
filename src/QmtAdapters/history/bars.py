"""原版 WT 的 CTA 实时与回测共用的沪深历史 K 线查询。"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import re

from qmt.proxy.v1 import history_pb2 as pb, reference_pb2 as ref

SHANGHAI = timezone(timedelta(hours=8), 'Asia/Shanghai')
PERIODS = {
    'd1': (pb.BAR_PERIOD_DAY, None),
    'm1': (pb.BAR_PERIOD_MINUTE, timedelta(minutes=1)),
    'm5': (pb.BAR_PERIOD_MINUTE_5, timedelta(minutes=5)),
}
ADJUSTMENTS = {
    'none': pb.ADJUSTMENT_RAW,
    'front': pb.ADJUSTMENT_FORWARD,
    'back': pb.ADJUSTMENT_BACKWARD,
    'front_ratio': pb.ADJUSTMENT_FORWARD_RATIO,
    'back_ratio': pb.ADJUSTMENT_BACKWARD_RATIO,
}


@dataclass(frozen=True)
class Bar:
    start: datetime  # 上海时区的周期起点，日线采用零时。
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


def shanghai(value):
    if value.utcoffset() is None:
        raise ValueError('history bounds must include a timezone')
    return value.astimezone(SHANGHAI)


def close_time(start, period):
    delta = PERIODS[period][1]
    return start + delta if delta else start.replace(hour=15)


def milliseconds(value):
    return int(value.timestamp() * 1000)


def expected_recent(days, period, start, as_of, count):
    result = []
    delta = PERIODS[period][1]
    for number in reversed(days):
        midnight = datetime.combine(from_day(number), time(), SHANGHAI)
        starts = (0,) if delta is None else (
            slot for first, end in ((780, 900), (570, 690))
            for slot in range(end - int(delta.total_seconds() // 60), first - 1, -int(delta.total_seconds() // 60))
        )
        for minute in starts:
            value = midnight + timedelta(minutes=minute)
            if start <= value and close_time(value, period) <= as_of:
                result.append(value)
                if len(result) == count:
                    return result[::-1]
    return result[::-1]


class HistorySource:
    def __init__(self, sdk):
        self.sdk = sdk

    def query(self, code, period, start, end, *, as_of, adjustment='none', allow_download_if_missing=False):
        """拉取半开窗口中的已闭合 K 线，同次请求所有页共用一个来源版本。"""
        start, end, as_of = map(shanghai, (start, end, as_of))
        symbol = qmt_code(code)
        if start >= end:
            raise ValueError('history start must precede end')
        # RPC 按 K 线起点筛选，右界严格排除当前尚未闭合的周期。
        if period == 'd1':
            final_start = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
            if as_of.hour < 15:
                final_start -= timedelta(days=1)
        else:
            delta = PERIODS[period][1]
            final_start = as_of.replace(second=0, microsecond=0)
            final_start -= timedelta(minutes=final_start.minute % (delta.seconds // 60))
            final_start -= delta
        end = min(end, final_start + timedelta(milliseconds=1))
        if start >= end:
            return HistoryResult((), 'qmt', True)
        request = pb.QueryBarsRequest(period=PERIODS[period][0], adjustment=ADJUSTMENTS[adjustment],
                                      allow_download_if_missing=allow_download_if_missing)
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
            for value in page.bars:
                stamp = datetime.fromtimestamp(value.start_ms / 1000, SHANGHAI)
                if (not start <= stamp < end or close_time(stamp, period) > as_of
                        or day_number(stamp.date()) != value.trading_day or (rows and rows[-1].start >= stamp)):
                    raise ValueError('QMT returned an invalid K-line timestamp')
                rows.append(Bar(stamp, value.open, value.high, value.low, value.close, value.volume, value.amount))
            token = info.next_page_token
            if not token:
                if scanned_through != request.query.range.end_ms:
                    raise ValueError('QMT history coverage ended before the requested boundary')
                return HistoryResult(tuple(rows), 'qmt', not gaps, version, tuple(sorted(gaps)))
            if token in tokens:
                raise ValueError('QMT history pagination repeated a token')
            tokens.add(token)
            request.query.page_token = token

    def get_bars(self, context, code, period, count, *, history_start, as_of=None,
                 allow_download_if_missing=False):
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
                    stamp = datetime.strptime(str(label), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI) - delta
                if history_start <= stamp and close_time(stamp, period) <= as_of:
                    rows.append(Bar(stamp, float(row['open']), float(row['high']), float(row['low']),
                                    float(row['close']), float(row['volume']), float(row['turnover'])))
        calendar = self.sdk.reference.GetTradingDays(ref.TradingDaysRequest(
            exchange=symbol[-2:], first_day=day_number(history_start.date()), last_day=day_number(as_of.date())),
            timeout=self.sdk.timeout)
        days = list(calendar.days)
        if days != sorted(set(days)) or any(
                not day_number(history_start.date()) <= day <= day_number(as_of.date()) for day in days):
            raise ValueError('QMT returned an invalid trading calendar')
        target = expected_recent(days, period, history_start, as_of, count)
        if len(target) == count and [bar.start for bar in rows] == target:
            return HistoryResult(tuple(rows), 'wt', True)
        if not target:
            return HistoryResult((), 'qmt', False)
        result = self.query(code, period, target[0], target[-1] + timedelta(milliseconds=1), as_of=as_of,
                            allow_download_if_missing=allow_download_if_missing)
        complete = result.complete and len(target) == count and [bar.start for bar in result.bars] == target
        return HistoryResult(result.bars, result.source, complete, result.source_version, result.gaps)
