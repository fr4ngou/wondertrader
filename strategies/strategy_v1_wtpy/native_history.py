"""八 ETF 使用验收过的 WT 因子，并通过原生 Reader 读取原价与前复权日线。"""
from ctypes import c_double, c_uint32
from hashlib import sha256
import json
import logging
from pathlib import Path

from history.bars import day_number, from_day
from history.factors import PROOF, SNAPSHOT, read_snapshot, wt_document, wt_rows
from history.wtpy_loader import QmtHistoryLoader


BENCHMARK = 'SSE.ETF.510300'
LOG = logging.getLogger(__name__)


def porter_digest(engine):
    return sha256(Path(engine.__wrapper__.api._name).read_bytes()).hexdigest()


class FactorInput:
    def __init__(self, root, codes, day):
        self.root, self.codes = root, tuple(codes)
        self.proof = json.loads((root / PROOF).read_bytes())
        self.source, self.document = self.for_day(day)

    def for_day(self, day):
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

    def check_porter(self, engine, purpose, reader=None):
        if purpose == 'online' and (not reader or self.proof.get('reader') != reader):
            raise ValueError('区间 Reader 尚未完成 510300 前复权验收，请重新运行 verify_qmt_factors.py')
        if porter_digest(engine) != self.proof['porters'][purpose]:
            raise ValueError('当前 WT Porter 与 510300 前复权验收时的版本不一致')

class EtfLiveHistoryLoader(QmtHistoryLoader):
    """使用与通用 CTA 相同的原价区间读取，并通过 WT 回调提供已核验因子。"""

    def __init__(self, source, *, as_of, calendar, factors, factor_day):
        super().__init__(source, as_of=as_of, calendar=calendar)
        self.factors, self.factor_day = factors, factor_day
        self._checked = None
        self._pending = None

    def ensure_session(self, context, day):
        stat = (self.factors.root / SNAPSHOT).stat()
        revision = day, stat.st_ino, stat.st_size, stat.st_mtime_ns
        if revision == self._checked:
            return False
        candidate = self.factors.for_day(day_number(day))
        changed = candidate != (self.factors.source, self.factors.document)
        if changed:
            self._pending = candidate
            try:
                if not context.stra_reload_adjustment_factors():
                    raise ValueError('WT 尚未重新加载本交易日已核验的复权因子')
            finally:
                self._pending = None
        self._checked = revision
        return changed

    def load_adj_factors(self, stdCode='', feeder=None):
        if stdCode or feeder is None:
            return False
        if self._pending is not None:
            source, document = self._pending
        else:
            try:
                source, document = self.factors.for_day(day_number(self.factor_day()))
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                LOG.warning('尚未取得完整的八 ETF 复权因子，策略会在求值前重新核验', exc_info=True)
                source, document = self.factors.source, self.factors.document
        for exchange, instruments in document.items():
            for instrument, rows in instruments.items():
                dates = (c_uint32 * len(rows))(*(row['date'] for row in rows))
                factors = (c_double * len(rows))(*(row['factor'] for row in rows))
                feeder(f'{exchange}.{instrument}', dates, factors)
        self.factors.source, self.factors.document = source, document
        return True


def factor_archive(storage):
    factors = Path(storage) / 'factors'
    if not (factors / PROOF).is_file():
        raise ValueError('缺少 510300 前复权对账凭证，请先完成 WT 复权验收')
    return factors


def saved_calendar(calendar):
    from market_data import local_days

    def days(first, last):
        return [from_day(day) for day in local_days(calendar, first, last)]

    first = max(from_day(bounds[0]) for bounds in calendar['calendar_coverage'].values())
    return days, first
