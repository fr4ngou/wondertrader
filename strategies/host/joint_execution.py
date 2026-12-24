"""联合 CTA 现货执行：按下一根有效开盘撮合，成员子账只用于归属。"""
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from math import isfinite

from src.QmtAdapters.account_ledger import AccountLedger, cumulative_fee


def allocate(total, limits, weights):
    """按权重分配整数单位，需求封顶，最大余数相同时按定义顺序。"""
    result = dict.fromkeys(limits, 0)
    active = {key: Fraction(str(weights[key])) for key, limit in limits.items() if limit}
    while total and active:
        denominator = sum(active.values())
        shares = {key: total * weight / denominator for key, weight in active.items()}
        capped = [key for key in active if shares[key] >= limits[key]]
        if capped:
            for key in capped:
                result[key] = limits[key]
                total -= limits[key]
                del active[key]
            continue
        for key, share in shares.items():
            result[key] = int(share)
            total -= result[key]
        for key in sorted(active, key=lambda key: shares[key] - result[key], reverse=True)[:total]:
            result[key] += 1
        break
    return result


def price_mills(value):
    """成交与估值共用十进制四舍五入。"""
    return int((Decimal(str(value)) * 1000).to_integral_value(rounding=ROUND_HALF_UP))


class Portfolio:
    """组账拥有唯一购买力；影子账按自身 FIFO 批次归属成本，不提供额外购买力。"""

    def __init__(self, settings, rules):
        self.settings = settings
        self.rules = rules
        self.t0 = frozenset(settings.get('t0_etfs') or ())
        self.ledger = AccountLedger.open(settings['initial_capital'])
        self.weights = settings['weights']
        expected = {settings['strategy'], *(member['instance_name'] for member in settings['members'])}
        if (len(expected) != len(settings['members']) + 1 or self.weights.keys() != expected
                or any(type(weight) not in (int, float) or not isfinite(weight) or weight <= 0
                       for weight in self.weights.values())):
            raise ValueError('权重须为覆盖全部成员的有限正数')
        self.books = {name: AccountLedger.open(settings['initial_capital']) for name in self.weights}
        self.members = {name: dict(signals=[], trades=[], targets={}, fees=0, unexecuted_qty=0,
                                   conflict_qty=0, exceptions=[]) for name in self.books}
        self.pending = {}
        self.marks = {}
        self.orders = []
        self.trades = []
        self.curve = {}
        self.peak = self.ledger.initial
        self.drawdown = 0
        self.fees = {key: str(value) for key, value in settings['fees'].items()}

    def position(self, name, code, day, valid=False):
        return self.books[name].position(code, day, t0=code in self.t0)['sellable_quantity' if valid else 'quantity']

    def reject(self, name, code, stamp, qty, reason):
        if qty:
            member = self.members[name]
            member['unexecuted_qty'] += qty
            member['exceptions'].append(dict(code=code, time=stamp, quantity=qty, reason=reason))
            if reason == 'conflict':
                member['conflict_qty'] += qty

    def decide(self, stamp, targets):
        for (name, code), target in targets.items():
            if int(target) != target or target < 0:
                raise ValueError('现货目标须为非负整数')
            member = self.members[name]
            member['targets'][code] = int(target)
            member['signals'].append(dict(time=stamp, code=code, target=int(target)))
            delta = int(target) - self.position(name, code, stamp // 10000)
            pending = self.pending.get(code)
            if pending and name in pending:
                when, prior = pending.pop(name)
                self.reject(name, code, when, abs(prior), 'superseded')
                if not pending:
                    del self.pending[code]
            if delta:
                self.pending.setdefault(code, {})[name] = (stamp, delta)

    def match(self, stamp, opens):
        purchases = []
        for code in sorted(self.pending.keys() & opens.keys()):
            pending = self.pending[code]
            if max(when for when, _ in pending.values()) >= stamp or not isfinite(opens[code]) or opens[code] <= 0:
                continue
            del self.pending[code]
            buys = {key: qty for key, (_, qty) in pending.items() if qty > 0}
            sells = {}
            for name, (_, delta) in pending.items():
                if delta < 0:
                    qty = min(-delta, self.position(name, code, stamp // 10000, valid=True))
                    self.reject(name, code, stamp, -delta - qty, 'not_sellable')
                    if qty:
                        sells[name] = qty
            conflict = min(sum(buys.values()), sum(sells.values()))
            for side, demands in ((2, sells), (1, buys)):
                if sum(demands.values()) > conflict:
                    if side == 2:
                        self.execute(code, stamp, opens[code], side, demands, conflict)
                    else:
                        purchases.append((code, demands, conflict))
                else:
                    for name, qty in demands.items():
                        self.reject(name, code, stamp, qty, 'conflict')

        for code, buys, conflict in purchases:
            self.execute(code, stamp, opens[code], 1, buys, conflict)

    def execute(self, code, stamp, opening, side, demands, conflict):
        day = stamp // 10000
        rule = self.rules[code]
        lot = int(rule['minlots'])
        slip = self.settings['slippage']
        tick = Decimal(str(rule['pricetick']))
        raw = Decimal(str(opening))
        offset = slip['value'] * (tick if slip['unit'] == 'ticks' else raw / 10000)
        price = price_mills(raw + (offset if side == 1 else -offset))
        if price <= 0:
            raise ValueError('滑点后成交价格须为正数')
        taxable = side == 2 and rule.get('taxable', False)
        requested = sum(demands.values()) - conflict
        limits = {name: qty // lot for name, qty in demands.items()}
        maximum = min(requested // lot, sum(limits.values()))
        weights = {key: Fraction(str(self.weights[key])) * qty for key, qty in limits.items()}
        net = allocate(maximum, limits, weights)
        residual = requested - maximum * lot
        if side == 1:
            low, high = 0, maximum
            while low < high:
                middle = (low + high + 1) // 2
                gross = middle * price * lot
                if gross + cumulative_fee(gross, self.fees) <= self.ledger.cash:
                    low = middle
                else:
                    high = middle - 1
            maximum = low
        else:
            gross = maximum * lot * price
            if cumulative_fee(gross, self.fees, taxable=taxable) > self.ledger.cash + gross:
                maximum = 0
        sizes = allocate(maximum, net, weights)
        fills = {key: size * lot for key, size in sizes.items() if size}
        for name, size in sizes.items():
            self.reject(name, code, stamp, (net[name] - size) * lot, 'cash')
            remaining = demands[name] - net[name] * lot
            odd = min(residual, remaining)
            residual -= odd
            self.reject(name, code, stamp, odd, 'lot_size')
            self.reject(name, code, stamp, remaining - odd, 'conflict')
        quantity = maximum * lot
        order = dict(code=code, time=stamp, side=side, requested=requested, filled=quantity)
        self.orders.append(order)
        if not quantity:
            return
        if sum(fills.values()) != quantity:
            raise ArithmeticError('组与成员成交数量不一致')
        fee = cumulative_fee(price * quantity, self.fees, taxable=taxable)
        fees = allocate(fee, dict.fromkeys(fills, fee), fills)
        self.ledger.apply_fill(code, day, side, quantity, price, fee, t0=code in self.t0)
        self.marks.setdefault(code, price)
        self.trades.append(dict(order, price=price, fee=fee, allocations=fills))
        for name, qty in fills.items():
            book = self.books[name]
            # 影子账垫款等增基准与现金，cash - initial 及盈亏不变；组账购买力只由真实成交改变。
            advance = max(0, fees[name] + (qty * price if side == 1 else 0) - book.cash)
            book.initial += advance
            book.cash += advance
            book.apply_fill(code, day, side, qty, price, fees[name], t0=code in self.t0)
            self.members[name]['fees'] += fees[name]
            self.members[name]['trades'].append(dict(code=code, time=stamp, side=side, price=price,
                                                      quantity=qty, fee=fees[name]))

    def mark(self, stamp, closes):
        self.marks.update({code: price_mills(price) for code, price in closes.items() if isfinite(price) and price > 0})
        value = self.ledger.valuation(self.marks)
        self.peak = max(self.peak, value['equity'])
        self.drawdown = max(self.drawdown, 1 - value['equity'] / self.peak)
        self.curve[stamp // 10000] = dict(value, fees=sum(item['fees'] for item in self.members.values()))

    def report(self):
        for code, pending in self.pending.items():
            for name, (stamp, delta) in pending.items():
                self.reject(name, code, stamp, abs(delta), 'end_of_replay')
        self.pending.clear()
        initial = self.ledger.initial
        budgets = allocate(initial, dict.fromkeys(self.books, initial), self.weights)
        for name, book in self.books.items():
            member = self.members[name]
            value = book.valuation(self.marks)
            member.update(pnl=value['pnl'], realized=value['realized'], unrealized=value['unrealized'],
                          capital_used=value['market_value'], cash_delta=book.cash - book.initial,
                          holdings={code: sum(lot.quantity for lot in lots) for code, lots in book.positions.items()})
            if self.settings['explicit_weights'] and budgets[name]:
                member.update(budget=budgets[name], return_pct=100 * value['pnl'] / budgets[name])
        totals = {field: sum(member[field] for member in self.members.values())
                  for field in ('pnl', 'cash_delta', 'fees', 'conflict_qty', 'unexecuted_qty')}
        value = self.ledger.valuation(self.marks)
        if initial + totals['pnl'] != value['equity'] or initial + totals['cash_delta'] != self.ledger.cash:
            raise ArithmeticError('组与成员现金或权益不一致')
        return dict(initial=initial, equity=value['equity'], cash=self.ledger.cash, **totals,
                    max_drawdown=self.drawdown, curve=self.curve, orders=self.orders, trades=self.trades,
                    members=self.members, reconciliation=dict(member_pnl=totals['pnl'], residual=0,
                    group_total_filled_qty=sum(trade['filled'] for trade in self.trades),
                    member_allocated_filled_qty=sum(trade['quantity'] for member in self.members.values()
                                                    for trade in member['trades'])))
