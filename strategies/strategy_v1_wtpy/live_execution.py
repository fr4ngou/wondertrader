"""基金份额执行日志。每次先核实前一笔的券商事实，再允许生成下一笔委托。"""
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import json
import sqlite3


def money(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("资金或价格无效")
    return number


def quantities(weights, prices, budget):
    """现金 ETF 使用每手 100 份和未复权单价，向下取整。"""
    if set(weights) != set(prices):
        raise ValueError("缺少策略证券或价格")
    allocation = {s: Fraction(money(w)) for s, w in weights.items()}
    if sum(allocation.values()) > 1:
        raise ValueError("目标权重总和超过一")
    return {s: int(w * Fraction(money(budget)) // (100 * Fraction(money(prices[s])))) * 100
            if w else 0 for s, w in allocation.items()}


class Execution:
    """用独占 SQLite 写锁防止同一策略状态被两个启动器接管。"""

    def __init__(self, directory, identity):
        self.lock = sqlite3.connect(directory / 'strategy-lock.sqlite', timeout=0)
        self.lock.execute('BEGIN IMMEDIATE')
        self.db = sqlite3.connect(directory / 'strategy.sqlite', timeout=0, check_same_thread=False)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS intents(id INTEGER PRIMARY KEY, '
                        'symbol TEXT, start_qty INTEGER, end_qty INTEGER, price TEXT, '
                        'native_boundary INTEGER, day INTEGER, settled INTEGER DEFAULT 0)')
        self.db.execute('CREATE TABLE IF NOT EXISTS fills(day INTEGER, market TEXT, execution_id TEXT, '
                        'broker TEXT, symbol TEXT, side INTEGER, qty INTEGER, price TEXT, '
                        'PRIMARY KEY(day,market,execution_id))')
        with self.db:
            if self.get('identity') is None:
                self.put('identity', identity)
            if self.get('identity') != identity:
                raise ValueError("状态目录属于其他资金配置、配对或账户")
        self.symbols = sorted(identity['symbols'])

    def close(self):
        self.db.close()
        self.lock.close()

    def get(self, key):
        row = self.db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?)', (key, json.dumps(value)))

    def reconcile(self, snapshot):
        """快照为完整分页的同日券商观测。原生插件日志只证明归属，逐笔和持仓共同证明成交。"""
        positions = snapshot['positions']
        actual = {s: positions.get(s, (0, 0))[0] for s in self.symbols}
        if any(q for s, (q, _) in positions.items() if s not in self.symbols):
            raise ValueError("专用策略账户出现外部持仓")
        owned = self.get('owned') or dict.fromkeys(self.symbols, 0)
        pending = self.db.execute('SELECT id,symbol,start_qty,end_qty,native_boundary,day '
                                  'FROM intents WHERE settled=0').fetchone()
        if pending is None:
            if owned != actual or snapshot['working']:
                raise ValueError("账户持仓或活动委托与策略账本不符")
            return True
        intent, symbol, start, end, boundary, day = pending
        records = snapshot['lookup'](boundary, day, symbol)
        if records is None or snapshot['day'] != day:
            return False
        broker, order = records
        if order is None or order.status not in (4, 6, 7) or snapshot['working']:
            return False
        side = 1 if end > start else 2
        if (order.side, order.ordered_quantity, order.instrument.stock_code) != (side, abs(end-start), symbol):
            raise ValueError("原生委托与策略意图冲突")
        with self.db:
            for f in snapshot['fills']:
                if f.broker_order_id != broker or f.instrument.stock_code != symbol:
                    continue
                if not f.execution_id or f.side != side or f.quantity <= 0 or money(f.price) <= 0:
                    raise ValueError("逐笔成交身份或方向无效")
                key = (day, symbol[-2:], f.execution_id)
                fact = (broker, symbol, side, f.quantity, str(money(f.price).normalize()))
                self.db.execute('INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?,?)', key + fact)
                if self.db.execute('SELECT broker,symbol,side,qty,price FROM fills WHERE day=? '
                                   'AND market=? AND execution_id=?', key).fetchone() != fact:
                    raise ValueError("成交编号冲突")
            qty = self.db.execute('SELECT COALESCE(SUM(qty),0) FROM fills WHERE day=? AND symbol=? AND broker=?',
                                  (day,symbol,broker)).fetchone()[0]
            if qty != order.filled_quantity or qty > abs(end-start):
                return False
            owned[symbol] = start + (qty if side == 1 else -qty)
            if actual != owned:
                return False
            self.put('owned', owned)
            self.db.execute('UPDATE intents SET settled=1 WHERE id=?', (intent,))
            if qty != abs(end-start):
                self.put('halted_cutoff', self.get('decision')['decision_cutoff'])
        return True

    def plan(self, decision, cycle_quantities, prices, snapshot):
        if decision.get('source_allocation_date') is None:
            raise ValueError("等待已定日期的配置权重")
        if set(decision['targets']) != set(self.symbols):
            raise ValueError("策略目标没有完整覆盖八 ETF")
        if not self.reconcile(snapshot):
            raise ValueError("等待原委托核对")
        if cycle_quantities != {s: snapshot['positions'].get(s, (0, 0))[0] for s in self.symbols}:
            raise ValueError("策略周期和券商持仓不一致")
        previous = self.get('decision')
        if previous:
            old = datetime.fromisoformat(previous['decision_cutoff'])
            new = datetime.fromisoformat(decision['decision_cutoff'])
            if new < old or (new == old and decision['input_sha256'] != previous['input_sha256']):
                raise ValueError("输入过时或同一时刻存在不同决策")
            if new == old:
                return
        # 专用账户以配置资金为上限；亏损时同时受当前真实净资产约束。
        budget = min(money(self.get('identity')['capital']), money(snapshot['assets']))
        targets = (self.get('targets') if previous and previous['targets'] == decision['targets']
                   and previous['configuration_sha256'] == decision['configuration_sha256']
                   else quantities(decision['targets'], prices, budget))
        with self.db:
            self.put('decision', decision)
            self.put('targets', targets)

    def dispatch(self, snapshot, prices, submit):
        """在单笔委托前持久化意图；提交结果未知时下次只核查，不再次调用 setter。"""
        if not self.reconcile(snapshot):
            return
        targets = self.get('targets')
        if not targets or self.get('halted_cutoff') == self.get('decision')['decision_cutoff']:
            return
        positions = snapshot['positions']
        changes = [(qty-positions.get(s,(0,0))[0], s) for s,qty in targets.items()]
        held_value = sum(money(prices[s])*positions.get(s,(0,0))[0] for s in targets)
        for delta, symbol in sorted(changes):
            if not delta:
                continue
            price = money(prices[symbol])
            if price <= 0 or (delta < 0 and -delta > positions[symbol][1]):
                return
            if delta > 0:
                cost = delta * price + money(self.get('identity')['fee_reserve_cny'])
                if cost > min(money(snapshot['cash']), money(self.get('identity')['capital']) - held_value):
                    return
            with self.db:
                self.db.execute('INSERT INTO intents(symbol,start_qty,end_qty,price,native_boundary,day) '
                                'VALUES(?,?,?,?,?,?)', (symbol,targets[symbol]-delta,targets[symbol],
                                str(price),snapshot['boundary'],snapshot['day']))
            submit(symbol, delta, price)
            return
