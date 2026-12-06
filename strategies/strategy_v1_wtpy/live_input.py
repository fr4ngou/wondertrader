"""用 QMT Proxy 的原价与等比前复权日线组装八 ETF 的当前可见输入。"""
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from math import isclose, isfinite

from guanheng_strategy_core.contracts import EvaluationBudget, FrozenHistory, canonical_bytes
from guanheng_strategy_core.features import REGIME_MA_PERIOD
from guanheng_strategy_core.models import DailyObservation, observation_close_at
from guanheng_strategy_v1 import (
    AnalysisBar, AnalysisWindow, CurrentHistoryView, RetainedInput, SYMBOLS,
    validate_retained_configuration,
)


@dataclass(frozen=True)
class DailyMarket:
    history: FrozenHistory  # 八只 ETF 的原始日线，价格元、数量份、金额元。
    analysis: AnalysisWindow  # 按最后一个已闭合交易日归一化的等比前复权行情。
    view: CurrentHistoryView  # 完整批次的内容身份和本进程实际取得时间。


def _query(broker, symbol, adjustment, days, labels):
    version, rows = broker.daily_bars(symbol, days[0], days[-1] + timedelta(days=1), adjustment)
    if not version or tuple(row.trading_day for row in rows) != labels:
        raise ValueError(f'{symbol} {adjustment} 日线版本或交易日覆盖不完整')
    return version, rows


def _prices(row):
    values = (row.open, row.high, row.low, row.close)
    if (not all(isfinite(x) and x > 0 for x in values)
            or row.high != max(values) or row.low != min(values)):
        raise ValueError('QMT 日线 OHLC 无效')
    return values


def build_daily_market(days, clock, read_pair, source_kind):
    """八证券按同一可见日期集合、原价和前复权配对，归一到该前缀末日。"""
    days = tuple(days)
    if (not REGIME_MA_PERIOD <= len(days) <= EvaluationBudget().max_history_days
            or any(type(day) is not date for day in days) or days != tuple(sorted(set(days)))):
        raise ValueError('八 ETF 的有序交易日窗口须满足策略预热及容量要求')
    if observation_close_at(days[-1]) > clock():
        raise ValueError('请求的日线尚未收盘')

    labels = tuple(int(day.strftime('%Y%m%d')) for day in days)
    observations, analysis_rows = [], []
    versions = {}
    for symbol in SYMBOLS:
        raw_version, raw, front_version, front = read_pair(symbol, days, labels)
        versions[symbol] = (raw_version, front_version)
        raw_sha = sha256(raw_version.encode()).hexdigest()
        front_sha = sha256(front_version.encode()).hexdigest()
        # 当最新除息日是今天时，终端可能已更新复权基准。统一归一到策略最近已闭合日。
        anchor = _prices(front[-1])[-1] / _prices(raw[-1])[-1]
        if not isfinite(anchor) or anchor <= 0:
            raise ValueError(f'{symbol} 等比前复权基准无效')
        for day, original, adjusted in zip(days, raw, front):
            prices, adjusted_prices = _prices(original), _prices(adjusted)
            ratio = adjusted.close / original.close
            if (not isfinite(ratio) or ratio <= 0 or not isfinite(original.amount) or original.amount < 0 or original.volume < 0
                    or original.volume != adjusted.volume or original.amount != adjusted.amount
                    or not all(isclose(a, p * ratio, rel_tol=1e-10, abs_tol=1e-10)
                               for p, a in zip(prices, adjusted_prices))):
                raise ValueError(f'{symbol} 原价与等比前复权行情不一致（{day}）')
            # 将来源提供的原价与复权版本分别绑定到本行。
            raw_row = DailyObservation(symbol, day, *prices, original.volume, original.amount,
                                       market_source_sha256=raw_sha)
            analysis_row = DailyObservation(symbol, day, *(p / anchor for p in adjusted_prices),
                                            original.volume, original.amount,
                                            market_source_sha256=front_sha)
            observations.append(raw_row)
            analysis_rows.append(AnalysisBar(analysis_row, original.close, ratio / anchor))

    source = sha256(canonical_bytes(dict(versions=versions, days=days, volume='share', amount='CNY'))).hexdigest()
    factor = sha256(canonical_bytes(dict(versions=versions, basis=days[-1], adjustment='front_ratio'))).hexdigest()
    received = clock()
    return DailyMarket(
        FrozenHistory(tuple(sorted(observations, key=lambda r: (r.trade_date, r.symbol))), source, factor),
        AnalysisWindow(days[-1], received, source, factor, tuple(sorted(analysis_rows,
                       key=lambda r: (r.observation.trade_date, r.observation.symbol))),
                       source_kind=source_kind),
        CurrentHistoryView(source, received),
    )


class LiveInputs:
    """一次完整取齐同一交易日窗口后才发布；盘中只复用已闭合日线。"""

    def __init__(self, broker, configuration):
        validate_retained_configuration(configuration)
        self.broker = broker
        self.configuration = configuration

    def history(self, days, clock):
        """days 为交易日历给出的完整日期前缀，末项是最近已闭合交易日。"""
        def read_pair(symbol, dates, labels):
            raw_version, raw = _query(self.broker, symbol, 'raw', dates, labels)
            front_version, front = _query(self.broker, symbol, 'front_ratio', dates, labels)
            return raw_version, raw, front_version, front
        return build_daily_market(days, clock, read_pair, 'qmt-proxy-front-ratio')

    def request(self, market, cycles, previous_exits, *, captured_at, valid_until, cutoff):
        """实时账户事实与周期逐轮更新；申赎等独立观测缺失时沿策略原缺失语义。"""
        return RetainedInput(self.configuration, market.history, market.analysis, market.view,
                             tuple(cycles), captured_at, valid_until, cutoff, tuple(previous_exits))
