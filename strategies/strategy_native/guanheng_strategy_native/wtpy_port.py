"""wtpy CTA 上下文与策略数量规划器的接缝，只在回测适配器中导入。"""
import math

from guanheng_wt_runtime.strategy_porter import Bar, Funds, Position, Prefix
from guanheng_wt_runtime.strategy_replay_facts import SessionError

from .wtpy_callbacks import CheckedStrategy


class WtpyPort:
    """逐次读取当前 CtaContext；周期、归属和数量模型继续由原会话管理。"""

    def __init__(self, context, symbols, volume_unit):
        self.context = context
        self.symbols = frozenset(symbols)
        # QMT Proxy 对 WT 交付股/份，旧冻结样本可能以手为单位。
        self.volume_divisor = {"share": 1, "lot": 100}[volume_unit]

    def daily_bar(self, row, volume, amount):
        # 旧冻结输入的现金 ETF 日线以 close 表达 settle。
        return Bar(int(row["date"]), 0, float(row["open"]), float(row["high"]), float(row["low"]),
                   float(row["close"]), float(row["close"]), float(amount), float(volume) / self.volume_divisor)

    def get_bars(self, symbol, period, count, *, main=False):
        source = self.context.stra_get_bars(symbol, period, count, isMain=main)
        bars = []
        if source is not None:
            for row in source.ndarray:
                bars.append(self.daily_bar(row, row["volume"], row["turnover"]))
        return Prefix(symbol, period, tuple(bars))

    def subscribe_bars(self, symbol, period):
        self.context.stra_sub_bar_events(symbol, period)

    def position(self, symbol):
        ctx = self.context
        return Position(symbol, ctx.stra_get_position(symbol), ctx.stra_get_position(symbol, True),
                        ctx.stra_get_first_entrytime(symbol), ctx.stra_get_last_entrytime(symbol))

    def funds(self):
        return Funds(*(self.context.stra_get_fund_data(flag) for flag in range(4)))

    def get_price(self, symbol):
        return self.context.stra_get_price(symbol)

    def targets(self):
        return tuple(sorted(self.context.stra_get_all_position().items()))

    def load_userdata(self, key):
        return self.context.user_load_data(key, "", str)

    def store_userdata(self, key, value):
        self.context.user_save_data(key, value)
        if self.load_userdata(key) != value:
            raise SessionError("wtpy 用户状态保存读回失配")

    def submit_targets(self, vector, tag):
        values = {row.symbol: row.quantity for row in vector}
        if len(values) != len(vector) or values.keys() != self.symbols:
            raise SessionError("目标须覆盖本回测的全部执行证券")
        for symbol, quantity in sorted(values.items()):
            self.context.stra_set_position(symbol, quantity, tag)
        actual = self.targets()
        projected = dict(actual)
        if not projected.keys() <= self.symbols or any(projected.get(s, 0) != q for s, q in values.items()):
            raise SessionError("模拟头寸目标读回失配")
        return actual

    def submit_conditional_targets(self, vector, limits, tag):
        """校验完整份额向量后提交 wtpy 限价条件，读回时条件本身尚不代表成交。"""
        values = {target.symbol: target.quantity for target in vector}
        prices = dict(limits)
        if len(values) != len(vector) or values.keys() != self.symbols or len(prices) != len(limits):
            raise SessionError("条件目标或限价含重复、缺少的证券")
        before = self.targets()
        pending = dict(before)
        changed = set()
        for symbol, qty in values.items():
            position = self.position(symbol)
            if not math.isfinite(qty) or qty < 0 or qty != int(qty) or qty < position.total - position.valid:
                raise SessionError("条件目标份额无效或涉及冻结份额")
            if pending.get(symbol, position.total) != position.total:
                raise SessionError("已有待成交目标")
            if qty != position.total:
                changed.add(symbol)
        if prices.keys() != changed or any(not math.isfinite(p) or p <= 0 for p in prices.values()):
            raise SessionError("变化目标需要一一对应的有效限价")
        for symbol, price in limits:
            self.context.stra_set_position(symbol, values[symbol], tag, limitprice=price)
        if self.targets() != before:
            raise SessionError("提交限价条件时原生持仓发生变化")
        return before
