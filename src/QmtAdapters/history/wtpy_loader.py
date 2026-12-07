"""由原版 wtpy 的两个 Porter 调用的 Python 历史预加载器。"""
from datetime import datetime
import logging
import os

import grpc
from wtpy import WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader

from .bars import PERIODS, close_time, day_number, qmt_code

LOG = logging.getLogger(__name__)


class QmtHistoryLoader(BaseExtDataLoader):
    def __init__(self, source, start, end, *, as_of, allow_download_if_missing=None):
        super().__init__()
        self.source = source
        self.start = start
        self.end = end
        self.as_of = as_of
        if allow_download_if_missing is None:
            value = os.getenv('QMT_HISTORY_ALLOW_DOWNLOAD_IF_MISSING', 'true').strip().lower()
            if value not in ('true', 'false'):
                raise ValueError('QMT_HISTORY_ALLOW_DOWNLOAD_IF_MISSING must be true or false')
            allow_download_if_missing = value == 'true'
        if type(allow_download_if_missing) is not bool:
            raise TypeError('allow_download_if_missing must be a boolean')
        self.allow_download_if_missing = allow_download_if_missing
        # 最近一次失败按合约和周期记录，严格回测可用它拒收运行结果。
        self.failures = {}

    def load_final_his_bars(self, stdCode, period, feeder):
        return self.load_raw_his_bars(stdCode, period, feeder)

    def load_raw_his_bars(self, stdCode, period, feeder):
        return self._load_series(stdCode, stdCode, period, feeder)

    def _load_series(self, stdCode, source_code, period, feeder, **query_options):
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
            result = self.source.query(source_code, period, self.start, self.end, as_of=cutoff,
                                       allow_download_if_missing=self.allow_download_if_missing, **query_options)
            if not result.complete:
                self.failures[stdCode, period] = f'QMT history gaps: {result.gaps}'
                LOG.error('Incomplete QMT history for %s %s: %s', stdCode, period, result.gaps)
                return False
            self.failures.pop((stdCode, period), None)
            if not result.bars:
                return False
            values = (WTSBarStruct * len(result.bars))()
            for target, bar in zip(values, result.bars):
                target.date = day_number(bar.start.date())
                if period != 'd1':
                    close = close_time(bar.start, period)
                    target.time = (target.date - 19900000) * 10000 + close.hour * 100 + close.minute
                target.open, target.high, target.low, target.close = bar.open, bar.high, bar.low, bar.close
                target.vol, target.money = bar.volume, bar.amount
            feeder(values, len(values))
            return True
        except (ValueError, TypeError, grpc.RpcError) as error:
            self.failures[stdCode, period] = str(error)
            LOG.exception('QMT history load failed for %s %s', stdCode, period)
            return False
