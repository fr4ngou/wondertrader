"""在线与回测引擎共用的历史加载器，以及在线 Reader 的交易日历配置。"""
from datetime import datetime, time, timedelta
import json
import logging
from pathlib import Path

import grpc
from wtpy import WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader

from .bars import MAX_BATCH_DAYS, PERIODS, SHANGHAI, day_number, from_day, qmt_code

LOG = logging.getLogger(__name__)


class QmtHistoryLoader(BaseExtDataLoader):
    """向实盘和回测 Reader 提供指定半开区间的 QMT 原价 K 线。"""

    def __init__(self, source, *, as_of, calendar=None):
        super().__init__()
        self.source = source
        self.as_of = as_of
        self.failures = {}
        self._coverage = {}
        self._closures = {}
        if calendar is not None:
            for exchange, market in (('SSE', 'SH'), ('SZSE', 'SZ')):
                first, last = calendar['calendar_coverage'][market]
                self._coverage[exchange] = (
                    datetime.combine(from_day(first), time.min, SHANGHAI),
                    datetime.combine(from_day(last) + timedelta(days=1), time.min, SHANGHAI))
                self._closures[exchange] = set(calendar.get('calendar_weekday_closures', {}).get(market, ()))

    def _suspensions(self, code, start, end, cutoff, rows, feeder):
        feed_days = getattr(feeder, 'suspended_days', None)
        query_days = getattr(self.source, 'query_daily_suspensions', None)
        if feed_days is None or query_days is None:
            return False
        closed = self._closures.get(code.partition('.')[0], ())
        present = {day_number(bar.time.date()) for bar in rows}
        closed_through = cutoff.astimezone(SHANGHAI)
        closed_through = closed_through.date() - timedelta(days=closed_through.hour < 15)
        day = start.date()
        last = min((end - timedelta(microseconds=1)).date(), closed_through)
        found = []
        while day <= last:
            limit = min(last, day + timedelta(days=MAX_BATCH_DAYS['1d'] - 1))
            missing = {number for offset in range((limit - day).days + 1)
                       if (current := day + timedelta(days=offset)).weekday() < 5
                       and (number := day_number(current)) not in present and number not in closed}
            if missing:
                result = query_days(code, min(missing), max(missing))
                found.extend(number for number, suspended in result.items() if suspended and number in missing)
            day = limit + timedelta(days=1)
        if found:
            feed_days(found)
        return bool(found)

    def load_bars_by_range(self, stdCode, period, start, end, feeder):
        raw = stdCode[:-1] if stdCode.endswith(('-', '+')) else stdCode
        if self.source is None or period not in PERIODS:
            return False
        try:
            qmt_code(raw)
        except ValueError:
            return False
        if self._coverage:
            # Agent 会拒绝整段越界请求。裁剪 QMT 请求后，Reader 仍核对全部目标标签。
            lower, upper = self._coverage[raw.partition('.')[0]]
            start, end = max(start, lower), min(end, upper)
            if start >= end:
                return False
        try:
            cutoff = self.as_of() if callable(self.as_of) else self.as_of
            if not isinstance(cutoff, datetime):
                raise TypeError('history cutoff must be a datetime')
            result = self.source.query(raw, period, start, end, as_of=cutoff, adjustment='none')
            if not result.complete:
                raise ValueError(f'History gaps: {result.gaps}')
            try:
                suspended = self._suspensions(raw, start, end, cutoff, result.bars, feeder)
            except (OSError, ValueError, TypeError, grpc.RpcError):
                # 保留已读到的 K 线。Reader 会检查其余缺口，未确认的日期按缺数处理。
                LOG.warning('Could not verify suspensions for %s', raw, exc_info=True)
                suspended = False
            self.failures.pop((stdCode, period), None)
            if not result.bars:
                return suspended
            values = (WTSBarStruct * len(result.bars))()
            for target, bar in zip(values, result.bars):
                if (bar.time.second or bar.time.microsecond
                        or period == 'd1' and (bar.time.hour or bar.time.minute)):
                    raise ValueError('K 线标签未对齐')
                target.date = day_number(bar.time.date())
                if period != 'd1':
                    target.time = (target.date - 19900000) * 10000 + bar.time.hour * 100 + bar.time.minute
                target.open, target.high, target.low, target.close = bar.open, bar.high, bar.low, bar.close
                target.vol, target.money = bar.volume, bar.amount
            return feeder(values, len(values)) is not False
        except (OSError, ValueError, TypeError, grpc.RpcError) as error:
            self.failures[stdCode, period] = str(error)
            LOG.exception('History load failed for %s %s', stdCode, period)
            return False


def prepare_live_history(engine, config, calendar, runtime):
    """核验同一套 Porter 和 Reader，配置在线交易日历，返回复权凭证所需的 Reader 摘要。"""
    from native_runtime import checked_reader_digest
    from proxy.exchange_calendar import calendar_version

    if datetime.now().astimezone().utcoffset() != timedelta(hours=8):
        raise ValueError('在线 WT 进程需要使用北京时间 UTC+8')
    if calendar['version'] != calendar_version(calendar):
        raise ValueError('交易日历版本不符')
    coverage = calendar['calendar_coverage']
    first = max(coverage[k][0] for k in ('SH', 'SZ'))
    last = min(coverage[k][1] for k in ('SH', 'SZ'))
    if not first <= day_number(datetime.now(SHANGHAI).date()) <= last:
        raise ValueError('沪深交易日历未覆盖今天')
    sh, sz = ([d for d in calendar['calendar_weekday_closures'][k] if first <= d <= last] for k in ('SH', 'SZ'))
    if sh != sz:
        raise ValueError('沪深日历不一致')
    digest = checked_reader_digest(engine, runtime)
    holidays = Path('wt-range-holidays.json').resolve()
    holidays.write_text(json.dumps({'CHINA': list(map(str, sh))}), encoding='ascii')
    config['basefiles']['holiday'] = str(holidays)
    config['data']['store']['module'] = 'WtDataStorage'
    return digest
