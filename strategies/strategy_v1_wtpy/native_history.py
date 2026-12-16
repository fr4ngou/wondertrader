"""八 ETF 使用验收过的 WT 因子，并通过原生 Reader 读取原价与前复权日线。"""
from copy import copy
from datetime import datetime, time, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import logging
from math import isfinite
from pathlib import Path
import sys

from history.bars import Bar, HistoryResult, SHANGHAI, day_number, from_day
from history.factors import PROOF, adjust_prices, read_snapshot, wt_document, wt_rows
from history.wtpy_loader import QmtHistoryLoader


BENCHMARK = 'SSE.ETF.510300'


def with_native_log(helper):
    """Windows DLL 也会输出 GBK。只为本次 DSB 调用替换日志回调，保留 wtpy 单例。"""
    if sys.platform != 'win32' or not hasattr(helper, 'cb_dthelper_log'):
        return helper

    def log(message):
        if not message:
            return
        try:
            text = message.decode('utf8')
        except UnicodeDecodeError:
            text = message.decode('gb18030', errors='replace')
        logging.info('%s', text)

    local = copy(helper)
    local.cb_dthelper_log = type(helper.cb_dthelper_log)(log)
    return local


def porter_digest(engine):
    return sha256(Path(engine.__wrapper__.api._name).read_bytes()).hexdigest()


class FactorInput:
    def __init__(self, root, codes, day):
        self.root, self.codes = root, tuple(codes)
        self.proof = json.loads((root / PROOF).read_bytes())
        self.source, self.document = self._read(day)

    def _read(self, day):
        snapshot = read_snapshot(self.root)
        records = snapshot['records']
        proof = self.proof
        if (proof['schema'] != 1 or proof['code'] != BENCHMARK or proof['source_id'] != snapshot['source_id']
                or set(proof['porters']) != {'online', 'backtest'}
                or proof['factors'] != wt_rows(records[BENCHMARK], proof['through'])):
            raise ValueError('510300 复权对账凭证与当前因子来源或版本不符')
        missing = [code for code in self.codes if records.get(code, {}).get('through', 0) < day]
        if missing:
            raise ValueError(f'以下 ETF 的复权因子尚未同步到 {day}：{", ".join(missing)}')
        return snapshot['source_id'], wt_document({code: records[code] for code in self.codes}, day)

    def write(self, path):
        path.write_text(json.dumps(self.document, allow_nan=False), encoding='ascii')
        return str(path)

    def check_porter(self, engine, purpose):
        if porter_digest(engine) != self.proof['porters'][purpose]:
            raise ValueError('当前 WT Porter 与 510300 前复权验收时的版本不一致')

    def check_session(self, day):
        if self._read(day_number(day)) != (self.source, self.document):
            raise ValueError('八 ETF 复权因子已更新，请重启策略以刷新 WT 缓存')


def factor_archive(storage):
    factors = Path(storage) / 'factors'
    if not (factors / PROOF).is_file():
        raise ValueError('缺少 510300 前复权对账凭证，请先完成 WT 复权验收')
    return factors


def saved_calendar(path):
    from market_data import local_days
    from proxy.exchange_calendar import load_calendar

    calendar = load_calendar(path)

    def days(first, last):
        return [from_day(day) for day in local_days(calendar, first, last)]

    first = max(from_day(bounds[0]) for bounds in calendar['calendar_coverage'].values())
    return days, first


class RawDaily:
    """通过 WT 原生 DSB 读取冻结同一份原价和前复权输入。"""
    def __init__(self, archive, calendar):
        self.archive = archive
        self.calendar = lru_cache(maxsize=4)(calendar)
        self.cache = {}

    def query(self, code, period, start, end, *, as_of):
        if period != 'd1':
            raise ValueError('八 ETF 复权加载器只读取本地日线')
        closed = as_of.date() - timedelta(days=as_of.hour < 15)
        through = min((end - timedelta(microseconds=1)).date(), closed)
        key = code, start, end, through
        if key in self.cache:
            return self.cache[key]
        if through < start.date():
            return HistoryResult((), 'wt', True)
        sessions = self.calendar(start.date(), through)
        target = [day_number(day) for day in sessions
                  if (stamp := datetime.combine(day, time.min, SHANGHAI)) < end
                  and stamp.replace(hour=15) <= as_of]
        exchange, _, symbol = code.split('.')
        path = self.archive / 'his/day' / exchange / (symbol + '.dsb')
        result = None
        if path.is_file() and target:
            from wtpy.wrapper import WtDataHelper
            stored = with_native_log(WtDataHelper()).read_dsb_bars(str(path))
            if stored is not None:
                fields = ('open', 'high', 'low', 'close', 'volume', 'turnover')
                rows = [(int(row['date']), tuple(float(row[field]) for field in fields)) for row in stored.ndarray
                        if target[0] <= row['date'] <= target[-1]]
                if ([stamp for stamp, _ in rows] == target
                        and all(all(isfinite(value) for value in values)
                                and 0 < values[2] <= min(values[0], values[3])
                                <= max(values[0], values[3]) <= values[1]
                                and min(values[4:]) >= 0 for _, values in rows)):
                    result = HistoryResult(tuple(Bar(datetime.combine(from_day(stamp), time.min, SHANGHAI),
                                                     *values) for stamp, values in rows), 'wt', True)
        if result is None:
            raise ValueError(f'WT 本地 DSB 缺少 {code} 已闭合的完整日线窗口')
        self.cache = {k: v for k, v in self.cache.items() if k[3] == key[3]}
        self.cache[key] = result
        return result


class FactorHistoryLoader(QmtHistoryLoader):
    def __init__(self, source, start, end, *, as_of, document):
        super().__init__(source, start, end, as_of=as_of)
        self.document = document

    def load_raw_his_bars(self, stdCode, period, feeder):
        if period != 'd1':
            return False  # 分钟线交给 WT 原生实时与历史 Reader。
        return super().load_raw_his_bars(stdCode, period, feeder)

    def load_final_his_bars(self, stdCode, period, feeder):
        if period != 'd1':
            return False
        if not stdCode.endswith(('-', '+')):
            return super().load_final_his_bars(stdCode, period, feeder)
        # pip 版 Porter 的内置复权回调可能缓存数据但返回空切片，走原生最终 K 线回调。
        code = stdCode[:-1]
        exchange, _, product_code = code.partition('.')
        factors = self.document.get(exchange, {}).get(product_code)
        if factors is None:
            self.failures[stdCode, period] = '缺少合约复权因子'
            return False
        return self._load_series(stdCode, code, period, feeder,
                                 transform=adjust_prices(factors, forward=stdCode.endswith('-')))
