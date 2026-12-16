"""标准 CTA 回调的回测错误传播，适用于独立的 wtpy 策略。"""
from dataclasses import dataclass
from wtpy import BaseCtaStrategy


class CheckedStrategy(BaseCtaStrategy):
    """ctypes 的回调异常不会自动传回 Python 主程序，保存首错并停止策略动作。"""

    def __init__(self, name):
        super().__init__(name)
        self.failure = None
        self.ended = False

    def dispatch(self, method, context, *args):
        if self.failure is None:
            try:
                if not context.is_backtest:
                    raise RuntimeError("此策略只接受回测上下文")
                method(context, *args)
            except Exception as exc:
                self.failure = exc

    def on_init(self, context):
        self.dispatch(self.initialize, context)

    def on_calculate(self, context):
        self.dispatch(self.calculate, context)

    def on_backtest_end(self, context):
        self.ended = True

    def check_end(self):
        if self.failure is not None:
            raise RuntimeError("wtpy 策略回调失败") from self.failure
        if not self.ended:
            raise RuntimeError("没有收到原生回测结束回调")

class SessionError(ValueError):
    """WT 回测账户事实不一致。"""


@dataclass(frozen=True)
class Funds:
    net: float  # 已扣费用的累计损益。
    realized: float  # 已平仓损益。
    dynamic: float  # 浮动盈亏。
    fees: float  # 累计费用。


@dataclass(frozen=True)
class Position:
    symbol: str  # WT 标准证券代码。
    total: float  # WT 总持仓读数。
    valid: float  # 可卖份额。
    first_entry: int  # 本轮持仓首次开仓时间。
    last_entry: int  # 最近开仓时间。


@dataclass(frozen=True)
class Target:
    symbol: str  # WT 标准证券代码。
    quantity: int  # 目标总份额。


class WtpyPort:
    """逐次读取当前 CtaContext；周期、归属和数量模型继续由原会话管理。"""

    def __init__(self, context, symbols):
        self.context = context
        self.symbols = frozenset(symbols)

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
