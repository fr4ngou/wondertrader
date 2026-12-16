"""从 WT 回测上下文读取八 ETF 日线和模拟账户，按收盘时刻推进策略。"""
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace
from hashlib import sha256
from typing import NamedTuple

from guanheng_strategy_core.contracts import EvaluationBudget, canonical_bytes
from guanheng_strategy_core.features import REGIME_MA_PERIOD
from guanheng_strategy_core.models import observation_close_at
from guanheng_strategy_native import QuantityPolicy
from cta_port import CheckedStrategy, WtpyPort, Target
from guanheng_strategy_v1 import (
    CycleExit, PositionCycle, RetainedConfig, RetainedHistoricalModel, RetainedInput,
    STRATEGY_ID, STRATEGY_VERSION, SYMBOLS, contextualize_diagnostics, summarize_diagnostics,
    validate_retained_configuration,
)
from account import buy_fee_basis, capture_wt_account
from quantity import advance_retained, evaluate_retained

from market import build_daily_market
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def wt_symbol(symbol):
    code, market = symbol.split(".")
    return {"SH": "SSE", "SZ": "SZSE"}[market] + ".ETF." + code


class Candle(NamedTuple):
    """WT 回测窗口中的原生 OHLCV 行。"""
    trading_day: int  # 上海交易日 YYYYMMDD。
    open: float  # 开盘价，元/份。
    high: float  # 最高价，元/份。
    low: float  # 最低价，元/份。
    close: float  # 收盘价，元/份。
    volume: float  # 原成交量，份。
    amount: float  # 原成交额，元。


def daily_bars(context, code, count):
    data = context.stra_get_bars(code, 'd1', count)
    if data is None:
        raise ValueError(f'WT 缺少 {code} 的日线')
    return tuple(Candle(int(r['date']), float(r['open']), float(r['high']), float(r['low']),
                        float(r['close']), float(r['volume']), float(r['turnover'])) for r in data.ndarray)

def _digest(value):
    return sha256(canonical_bytes(value)).hexdigest()


class DateReplayStrategy(CheckedStrategy):
    """日线决策在收盘回调中执行，实际成交、可卖份额、资金损益均由 CtaMocker 提供。"""

    def __init__(self, start, end, initial_capital_cny, fee_reserve_cny, budget_fraction, *, sessions, fees=None):
        super().__init__('resonance_v1')
        self.start, self.end = start, end
        self.policy = QuantityPolicy(str(initial_capital_cny), 'backtest-settings')
        self.configuration = RetainedConfig('wtpy-date-replay-v1', budget_fraction)
        validate_retained_configuration(self.configuration)
        self.reserve = str(fee_reserve_cny)
        self.fees = {} if fees is None else fees
        self.fee_source = 'wt-fees:' + _digest(self.fees)
        self.mapping = {s: wt_symbol(s) for s in SYMBOLS}
        self.session_id = _digest((start, end, self.configuration, self.policy, self.fee_source, self.reserve))
        self.sessions = tuple(sessions)  # 沪深共同交易日，含预热。
        self.porter = None
        self.state = None
        self.exits = ()
        self.cycles = {}
        self.days = []
        self.records = []
        self.prefix = ()
        self.market_hash = sha256()
        self.prior_weights = None

    def initialize(self, context):
        self.porter = WtpyPort(context, self.mapping.values())
        funds = self.porter.funds()
        if self.porter.targets() or any((funds.net, funds.realized, funds.fees, funds.dynamic)):
            raise ValueError('新的八 ETF 回测需要初始空仓且无损益')
        for symbol, code in self.mapping.items():
            for series in (code, code + '-'):
                context.stra_prepare_bars(series, 'd1', 2, isMain=series == code and symbol == '510300.SH')

    def _bars(self, context, code):
        # 多取一根识别前缀超出模型容量，避免 WT 只返回滚动尾部而重置策略历史。
        count = EvaluationBudget().max_history_days + 1
        return daily_bars(context, code, count)

    def _market(self, context, day):
        labels, pairs, closes = None, {}, {}
        for symbol, code in self.mapping.items():
            raw, front = self._bars(context, code), self._bars(context, code + '-')
            raw_dates = tuple(r.trading_day for r in raw)
            if (not raw_dates or raw_dates[-1] != day or raw_dates != tuple(sorted(set(raw_dates)))
                    or raw_dates != tuple(r.trading_day for r in front)
                    or labels is not None and labels != raw_dates):
                raise ValueError(f'WT {symbol} 的原价或前复权日期与收盘时点不符')
            labels = raw_dates
            pairs[symbol] = (_digest(raw), raw, _digest(front), front)
            closes[code] = raw[-1].close
            if getattr(self, 'replay', None):
                self.replay.bar(context, code, day, raw[-1][1:5])
        last = bisect_right(self.sessions, day)
        if labels != self.sessions[:last]:
            raise ValueError('WT 日线缺少交易日或含非交易日，请核对历史数据')
        if self.prefix and labels[:-1] != self.prefix:
            raise ValueError('WT 回测日线前缀中断或调度漏日')
        self.prefix = labels
        self.market_hash.update(bytes.fromhex(_digest(
            (day, [(s, p[0], p[2]) for s, p in pairs.items()]))))
        if len(labels) < REGIME_MA_PERIOD:
            return None, closes
        dates = tuple(datetime.strptime(str(d), '%Y%m%d').date() for d in labels)
        return build_daily_market(dates, lambda: datetime.now(timezone.utc),
                                  lambda symbol, dates, labels: pairs[symbol], 'wt-replay-front-ratio'), closes

    def _position_cycles(self, capture):
        cycles = []
        for position, raw in zip(capture.observation.positions, capture.positions, strict=True):
            symbol, quantity = position.symbol, position.actual
            previous = self.cycles.get(symbol)
            if quantity and previous is None:
                opened = datetime.strptime(str(raw.first_entry), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)
                previous = PositionCycle(symbol, 'held', quantity, capture.observation.native_observation_id,
                                         _digest((self.session_id, symbol, raw.first_entry)), opened)
            if quantity:
                cycle = replace(previous, quantity=quantity, source_sha256=capture.observation.native_observation_id)
                self.cycles[symbol] = cycle
            else:
                self.cycles.pop(symbol, None)
                cycle = PositionCycle(symbol, 'flat', 0, capture.observation.native_observation_id)
            cycles.append(cycle)
        return tuple(cycles)

    def calculate(self, context):
        day, minute = context.stra_get_date(), context.stra_get_time()
        if (self.porter is None or self.porter.context is not context or minute != 1500
                or not self.start <= day <= self.end or self.days and self.days[-1] >= day):
            raise ValueError('八 ETF 回测需要按交易日递增的 WT 收盘回调')
        market, closes = self._market(context, day)
        self.days.append(day)
        record = dict(trading_date=day, minute=minute, status='warming_up', reason='等待百日预热', result=None)
        self.records.append(record)
        if market is None:
            return
        cutoff = observation_close_at(market.analysis.basis_date)
        capture = capture_wt_account(self.porter, cutoff.astimezone(SHANGHAI), market.view.dataset_sha256,
            mapping=self.mapping, closes=closes, session_id=self.session_id, sequence=len(self.days),
            initial_capital_cny=self.policy.initial_capital_cny, fee_reserve_cny=self.reserve,
            fee_source=self.fee_source, market_source='wt-replay:raw-d1')
        cycles = self._position_cycles(capture)
        active = {(c.symbol, c.cycle_id) for c in cycles if c.quantity}
        exits = tuple(e for e in self.exits if (e.symbol, e.cycle_id) in active)
        request = RetainedInput(self.configuration, market.history, market.analysis, market.view, cycles,
                                cutoff, cutoff + timedelta(seconds=1), cutoff, exits)
        model = RetainedHistoricalModel(market.view.dataset_sha256, market.history.factor_revision,
                                        market.analysis.basis_date, market.view.received_at)
        decision = evaluate_retained(request, self.policy, historical_model=model,
                                    previous_target=self.state.target if self.state else None)
        result = decision.result.to_dict()
        basis = replace(capture.basis, input_sha256=result['input_sha256'])

        def fee_basis(target, basis, observation):
            return buy_fee_basis(target, self.policy, basis, observation, self.mapping, self.fees,
                                 self.fee_source, split_fills=False)

        outcome = advance_retained(decision.target, self.policy, capture.observation, basis,
                                      self.state, basis_for_target=fee_basis)
        if outcome.submit_targets:
            self.porter.submit_targets(tuple(Target(self.mapping[t.symbol], t.shares)
                                             for t in outcome.submit_targets), 'resonance_v1')
        self.state = outcome.state
        self.exits = tuple(CycleExit(e['symbol'], e['cycle_id'], date.fromisoformat(e['trade_date']), e['path'])
                           for e in result['next_exits'])
        diagnostics = contextualize_diagnostics(result['diagnostics'], targets=result['targets'],
                                                previous_targets=self.prior_weights)
        self.prior_weights = result['targets']
        summary = {key: result[key] for key in ('targets', 'exit_paths', 'next_exits', 'holding_days')}
        summary.update(input_sha256=result['input_sha256'], diagnostics=summarize_diagnostics(diagnostics))
        record.update(status=outcome.status, reason=outcome.reason, result=summary)

    def summary(self):
        evaluated = sum(r['result'] is not None for r in self.records)
        if not evaluated:
            raise ValueError('回测未完成八 ETF 求值，请检查回放期间及百日日线预热')
        return dict(strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION,
                    initial_capital_cny=self.policy.initial_capital_cny, first_day=self.days[0],
                    last_day=self.days[-1], calculated_days=len(self.days), evaluated_days=evaluated,
                    market_sha256=self.market_hash.hexdigest(), execution_qualified=False)
