"""可选的固定区间历史加载和在线 Reader 的交易日历配置。"""
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path

import grpc
from wtpy import WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader

from .bars import PERIODS, SHANGHAI, close_time, day_number, qmt_code, shanghai

LOG = logging.getLogger(__name__)


class QmtHistoryLoader(BaseExtDataLoader):
    """仅供显式选择 QMT 历史源的回测使用，调用方须包含预热期。"""

    def __init__(self, source, *, as_of, start, end):
        super().__init__()
        if not all(isinstance(t, datetime) for t in (start, end, as_of)):
            raise ValueError('固定历史区间须同时提供 start、end 和固定的 as_of')
        self.start, self.end, self.as_of = map(shanghai, (start, end, as_of))
        if self.start >= self.end:
            raise ValueError('历史区间起点必须早于终点')
        self.source = source
        self.failures = {}

    def load_raw_his_bars(self, stdCode, period, feeder):
        raw = stdCode[:-1] if stdCode.endswith(('-', '+')) else stdCode
        if self.source is None or period not in PERIODS:
            return False
        try:
            qmt_code(raw)
        except ValueError:
            return False
        try:
            start, end, cutoff = self.start, self.end, self.as_of
            result = self.source.query(raw, period, start, end, as_of=cutoff, adjustment='none')
            if not result.complete:
                raise ValueError(f'History gaps: {result.gaps}')
            if not result.bars:
                return True
            values = (WTSBarStruct * len(result.bars))()
            previous = None
            for target, bar in zip(values, result.bars):
                stamp = shanghai(bar.time)
                if (not start <= stamp < end or close_time(stamp, period) > cutoff
                        or previous is not None and stamp <= previous):
                    raise ValueError('K 线标签越界或乱序')
                if (stamp.second or stamp.microsecond or period == 'm5' and stamp.minute % 5
                        or period == 'd1' and (stamp.hour or stamp.minute)):
                    raise ValueError('K 线标签未对齐')
                previous = stamp
                target.date = day_number(stamp.date())
                if period != 'd1':
                    target.time = (target.date - 19900000) * 10000 + stamp.hour * 100 + stamp.minute
                target.open, target.high, target.low, target.close = bar.open, bar.high, bar.low, bar.close
                target.vol, target.money = bar.volume, bar.amount
            return feeder(values, len(values)) is not False
        except (OSError, ValueError, TypeError, OverflowError, KeyError, grpc.RpcError) as error:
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
