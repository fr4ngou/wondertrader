"""人民币现货账本。金额和价格为整数厘；存储、交易日历与事件去重由调用方负责。"""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional


def continuous(local):
    minute = local.hour * 60 + local.minute
    return 570 <= minute < 690 or 780 <= minute < 897


def natural(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("数量或金额无效")
    return value


def initial_mills(amount):
    value = Decimal(str(amount))
    if not value.is_finite() or not 0 < value <= 10**12 or value.as_tuple().exponent < -2:
        raise ValueError("初始资金须为正数，最多两位小数")
    return int(value * 1000)


def cumulative_fee(gross, settings, *, taxable=False):
    """一笔委托累计收费，先按累计成交额算整单费用，再减前次已扣金额。"""
    if not natural(gross):
        return 0

    def rate(key):
        cents = Decimal(gross) * Decimal(settings[key]) / 100000
        return int(cents.to_integral_value(rounding=ROUND_HALF_UP)) * 10

    commission = max(int(Decimal(settings["minimum_fee"]) * 1000), rate("commission_bps"))
    return commission + (rate("sell_tax_bps") if taxable else 0)


def sell_fee_reserve(price, cumulative, charged, settings, *, taxable=False):
    """Cover the largest cash debit across prefixes of future fills of a sell order."""
    def debit(proceeds):
        return cumulative_fee(cumulative + proceeds, settings, taxable=taxable) - charged - proceeds

    minimum_debit = debit(price)
    # Each rate is capped at 10%. Cent rounding for commission and tax can add at most
    # 20 mills to the fee change. At 25 extra mills the proceeds always cover that change.
    if minimum_debit + 20 <= 0:
        return 0
    return max(0, minimum_debit, *(debit(price + extra) for extra in range(1, 25)))


@dataclass(frozen=True)
class Lot:
    day: int  # 买入交易日（YYYYMMDD）
    quantity: int  # 该批次剩余数量
    cost: Optional[int]  # 剩余总成本（厘，1000 厘 = 1 元）；None 表示成本未知

    def __post_init__(self):
        natural(self.day)
        natural(self.quantity, 1)
        if self.cost is not None:
            natural(self.cost)


@dataclass
class AccountLedger:
    initial: int  # 初始资金（厘）
    cash: int  # 当前现金余额（厘）
    positions: dict = field(default_factory=dict)  # 按证券代码保存的持仓批次
    opening_value: int = 0  # 期初持仓市值（厘）

    def __post_init__(self):
        natural(self.initial, 1)
        natural(self.cash)
        natural(self.opening_value)

    @classmethod
    def open(cls, amount):
        mills = initial_mills(amount)
        return cls(mills, mills)

    @staticmethod
    def reserve(side, price, remaining, fee_due):
        """卖单须覆盖最小一次成交可能付不起的费用。"""
        natural(price, 1)
        natural(remaining, 1)
        natural(fee_due)
        if side == 1:
            return price * remaining + fee_due
        if side == 2:
            return max(0, fee_due - price)
        raise ValueError("未知买卖方向")

    def available(self, frozen):
        return self.cash - natural(frozen)

    def position(self, symbol, day, t0=False, frozen=0):
        lots = self.positions.get(symbol, ())
        if any(lot.day > day for lot in lots):
            raise ValueError("交易日早于持仓批次")
        quantity = sum(lot.quantity for lot in lots)
        today = sum(lot.quantity for lot in lots if lot.day == day)
        sellable = quantity - natural(frozen) - (0 if t0 else today)
        if sellable < 0:
            raise ValueError("冻结量超过可卖持仓")
        return dict(
            quantity=quantity,
            yesterday_quantity=quantity - today,
            sellable_quantity=sellable,
            frozen_quantity=frozen,
        )

    def apply_fill(self, symbol, day, side, quantity, price, fee, *, t0=False):
        """仅记本次成交。先完整校验再替换状态，卖出按先进先出结转。"""
        value = natural(quantity, 1) * natural(price, 1)
        cash = self.cash - natural(fee)
        current = self.position(symbol, day, t0)
        lots = self.positions.get(symbol, [])
        if side == 1:
            cash -= value
            updated = [*lots, Lot(day, quantity, value + fee)]
        elif side == 2:
            if quantity > current["sellable_quantity"]:
                raise ValueError("可卖持仓不足")
            cash += value
            updated = []
            left = quantity
            for lot in lots:
                used = min(left, lot.quantity)
                left -= used
                if used < lot.quantity:
                    cost = None if lot.cost is None else lot.cost - lot.cost * used // lot.quantity
                    updated.append(Lot(lot.day, lot.quantity - used, cost))
        else:
            raise ValueError("未知买卖方向")
        if cash < 0:
            raise ValueError("可用资金不足")
        self.cash = cash
        if updated:
            self.positions[symbol] = updated
        else:
            self.positions.pop(symbol, None)

    def valuation(self, marks):
        value = sum(natural(marks[s], 1) * lot.quantity for s, lots in self.positions.items() for lot in lots)
        costs = [lot.cost for lots in self.positions.values() for lot in lots]
        unrealized = None if None in costs else value - sum(costs)
        equity = self.cash + value
        pnl = equity - self.initial - self.opening_value
        return dict(
            market_value=value,
            equity=equity,
            pnl=pnl,
            unrealized=unrealized,
            realized=None if unrealized is None else pnl - unrealized,
        )
