"""由原版 wtpy 的两个 Porter 调用的 Python 历史预加载器。"""
from datetime import datetime
import logging

import grpc
from wtpy import WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader

from .bars import PERIODS, day_number, qmt_code

LOG = logging.getLogger(__name__)


class QmtHistoryLoader(BaseExtDataLoader):
    def __init__(self, source, start, end, *, as_of):
        super().__init__()
        self.source = source
        self.start = start
        self.end = end
        self.as_of = as_of
        # 最近一次失败按合约和周期记录，严格回测可用它拒收运行结果。
        self.failures = {}

    def load_final_his_bars(self, stdCode, period, feeder):
        return self.load_raw_his_bars(stdCode, period, feeder)

    def load_raw_his_bars(self, stdCode, period, feeder):
        return self._load_series(stdCode, stdCode, period, feeder)

    def _load_series(self, stdCode, source_code, period, feeder, *, transform=None, **query_options):
        """按来源代码查询，失败记录保留 WT 请求的完整代码（含复权后缀）。"""
        if period not in PERIODS:
            return False
        try:
            qmt_code(source_code)
        except ValueError:
            return False
        try:
            cutoff = self.as_of() if callable(self.as_of) else self.as_of
            if not isinstance(cutoff, datetime):
                raise TypeError('history cutoff must be a datetime')
            result = self.source.query(source_code, period, self.start, self.end, as_of=cutoff, **query_options)
            if not result.complete:
                self.failures[stdCode, period] = f'History gaps: {result.gaps}'
                LOG.error('Incomplete history for %s %s: %s', stdCode, period, result.gaps)
                return False
            self.failures.pop((stdCode, period), None)
            if not result.bars:
                return False
            values = (WTSBarStruct * len(result.bars))()
            for target, bar in zip(values, result.bars):
                if transform:
                    bar = transform(bar)
                target.date = day_number(bar.time.date())
                if period != 'd1':
                    target.time = (target.date - 19900000) * 10000 + bar.time.hour * 100 + bar.time.minute
                target.open, target.high, target.low, target.close = bar.open, bar.high, bar.low, bar.close
                target.vol, target.money = bar.volume, bar.amount
            feeder(values, len(values))
            return True
        except (OSError, ValueError, TypeError, grpc.RpcError) as error:
            self.failures[stdCode, period] = str(error)
            LOG.exception('History load failed for %s %s', stdCode, period)
            return False
