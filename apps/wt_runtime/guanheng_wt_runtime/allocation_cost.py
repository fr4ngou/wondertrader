"""同一归属账的移动加权成本。原成交和划转是唯一来源，成本行可重建。"""
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, localcontext
from fractions import Fraction

from .allocation_money import decimal_value
from .allocation_records import Records


_COST_CONTEXT = Context(prec=96, Emin=MIN_EMIN, Emax=MAX_EMAX)


@dataclass(frozen=True)
class PositionCostView:
    """策略自有逐证券成本；缺成本只影响观察。"""
    remaining_cost_cny: str | None  # 已归属剩余成本（元），缺证据为None，空仓为零。显示舍入前保留12位。
    average_cost_cny: str | None  # 含买入费用的每份成本（元），空仓或成本未知为None。
    realized_pnl_cny: str | None  # 已扣卖出费用的累计已实现盈亏（元），缺历史为None。


class PositionCosts:
    """借用原分账事务；定位一条持仓和一笔买入引用，无需读取历史。"""
    def __init__(self, db, wire):
        self.positions = Records(db, 'position_cost', wire)  # 逐策略证券的派生持仓状态。
        self.buy_references = Records(db, 'buy_cost_basis', wire)  # 一笔已分配买入的周期及当时留存比例。
        self.wire = wire  # 原账本规范编码，同时用于组合键。

    @staticmethod
    def _read(rows, key):
        try:
            return rows.get(key)
        except ValueError:
            return None  # 原校验拒绝损坏的派生行；原成交及份额仍可用。

    def seed(self, strategy, symbol, shares):
        self.positions[self.wire([strategy, symbol])] = self._starting(shares, complete=shares == 0)

    @staticmethod
    def _starting(shares, *, complete=False):
        return dict(
            shares=shares,  # 原分账份额水位，用于识别未重建或已回退的投影。
            cost_cents=None if shares else '0',  # 当前剩余成本（分），缺来源保持None。
            realized_cents='0' if complete else None,  # 累计净已实现盈亏（分），覆盖不完整保持None。
            cycle=None,  # 原开仓成交或划转标识，用于识别费用属于已结束周期。
            retention='1')  # 当前周期内各次部分卖出保留比例的连乘。

    def move(self, strategy, symbol, before, quantity, gross_cents, *, fill_id=None, transfer_id=None):
        """按原已归属份额推进正买负卖；本金为原实际分配的整数分。"""
        key = self.wire([strategy, symbol])
        row = self._read(self.positions, key)
        if row is None or row['shares'] != before:
            row = self._starting(before)
            self.positions[key] = row
        remaining = row['cost_cents']
        with localcontext(_COST_CONTEXT):
            if quantity > 0:
                if not before:
                    row.update(cycle=fill_id or transfer_id, retention='1')
                if fill_id is not None:
                    self.buy_references[self.wire([fill_id, strategy])] = {
                        'cycle': row['cycle'],  # 此原买入所属策略证券的成本周期。
                        'retention': row['retention'],  # 本次原买入前的留存比例，用于费用差额回算。
                    }
                if remaining is not None:
                    row['cost_cents'] = str(Decimal(remaining)+gross_cents)
            else:
                after = before+quantity
                if remaining is None:
                    row['realized_cents'] = None
                else:
                    released = Decimal(remaining)*(-quantity)/before
                    row['cost_cents'] = str(Decimal(remaining)-released)
                    if row['realized_cents'] is not None:
                        row['realized_cents'] = str(Decimal(row['realized_cents'])+gross_cents-released)
                if after:
                    row['retention'] = str(Decimal(row['retention'])*after/before)
                else:
                    row.update(cost_cents='0', retention='1')
        row['shares'] = before+quantity

    def fee_delta(self, strategy, symbol, side, fill_id, delta_cents):
        """买入费用按原买入后的持仓留存比例重算，卖出费用直接调整已实现盈亏。"""
        if not delta_cents:
            return
        row = self._read(self.positions, self.wire([strategy, symbol]))
        if row is None:
            return
        delta = decimal_value(Fraction(delta_cents))
        with localcontext(_COST_CONTEXT):
            held = Decimal(0)
            if side == 'buy':
                reference = self._read(self.buy_references, self.wire([fill_id, strategy]))
                if reference is None:
                    # 缺历史买入引用时仅撤销受影响证券的成本资格，原手续费照常入账。
                    if row['shares']:
                        row['cost_cents'] = None
                    row['realized_cents'] = None
                    return
                if row['shares'] and reference['cycle'] == row['cycle']:
                    held = delta*Decimal(row['retention'])/Decimal(reference['retention'])
                    if row['cost_cents'] is not None:
                        row['cost_cents'] = str(Decimal(row['cost_cents'])+held)
            if row['realized_cents'] is not None:
                row['realized_cents'] = str(Decimal(row['realized_cents'])-(delta-held))

    def view(self, strategy, symbol, shares):
        row = self._read(self.positions, self.wire([strategy, symbol]))
        if row is None or row['shares'] != shares:
            return PositionCostView(None if shares else '0.00', None, None)
        cost, realized = row['cost_cents'], row['realized_cents']
        with localcontext(_COST_CONTEXT):
            cost = None if cost is None else Decimal(cost)/100
            return PositionCostView(
                None if cost is None else format(cost, '.12f'),
                None if not shares or cost is None else format(cost/shares, '.6f'),
                None if realized is None else format(Decimal(realized)/100, '.2f'))

    def save(self):
        self.positions.save()
        self.buy_references.save()
