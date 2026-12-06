"""基金份额执行日志。每次先核实前一笔的券商事实，再允许生成下一笔委托。"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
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
        # 旧日志没有成交时间；只允许从同一笔券商成交补录。
        if 'executed_at_ms' not in {row[1] for row in self.db.execute('PRAGMA table_info(fills)')}:
            self.db.execute('ALTER TABLE fills ADD COLUMN executed_at_ms INTEGER')
        self.db.execute('CREATE INDEX IF NOT EXISTS fills_order ON fills(day,symbol,broker)')
        self.identity_hash = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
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

    def _record_fill(self, fill, day):
        symbol = fill.instrument.stock_code
        if not fill.execution_id or fill.quantity <= 0 or money(fill.price) <= 0:
            raise ValueError("逐笔成交身份、价格或份额无效")
        key = (day, symbol[-2:], fill.execution_id)
        fact = (fill.broker_order_id, symbol, fill.side, fill.quantity, str(money(fill.price).normalize()))
        stamp = getattr(fill, 'executed_at_ms', None) or None
        if stamp is not None:
            local = datetime.fromtimestamp(stamp / 1000, timezone(timedelta(hours=8)))
            if int(local.strftime('%Y%m%d')) != day:
                raise ValueError("逐笔成交时间与交易日冲突")
        self.db.execute('INSERT OR IGNORE INTO fills(day,market,execution_id,broker,symbol,side,qty,'
                        'price,executed_at_ms) VALUES(?,?,?,?,?,?,?,?,?)', key + fact + (stamp,))
        row = self.db.execute('SELECT broker,symbol,side,qty,price,executed_at_ms FROM fills '
                              'WHERE day=? AND market=? AND execution_id=?', key).fetchone()
        if row[:5] != fact or (row[5] is not None and stamp is not None and row[5] != stamp):
            raise ValueError("成交编号或成交时间冲突")
        if row[5] is None and stamp is not None:
            self.db.execute('UPDATE fills SET executed_at_ms=? WHERE day=? AND market=? AND execution_id=?',
                            (stamp,) + key)

    def _legacy_opening(self, symbol, quantity):
        """旧日志按串行委托写入。逆推至最近的零持仓，定位该次开仓的券商委托。"""
        for day, broker, side, qty in self.db.execute(
                'SELECT day,broker,side,qty FROM fills WHERE symbol=? ORDER BY rowid DESC', (symbol,)):
            quantity -= qty if side == 1 else -qty
            if quantity < 0:
                break
            if quantity == 0:
                return day, broker
        raise ValueError("旧持仓缺少可核实的开仓成交")

    def _opened_at(self, snapshot, symbol, day, broker):
        query = ('SELECT execution_id,executed_at_ms FROM fills '
                 'WHERE day=? AND symbol=? AND broker=? AND side=1')
        key = (day, symbol, broker)
        times = dict(self.db.execute(query, key))
        if day == snapshot['day'] and None in times.values():
            # 只补录已核实逐笔缺少的时间；未匹配的成交无法改变该次开仓。
            for fill in snapshot['fills']:
                if (fill.broker_order_id == broker and fill.instrument.stock_code == symbol
                        and fill.execution_id in times):
                    self._record_fill(fill, day)
            times = dict(self.db.execute(query, key))
        if not times or None in times.values():
            raise ValueError("开仓成交缺少券商时间，需要核对原逐笔成交")
        return datetime.fromtimestamp(min(times.values()) / 1000, timezone.utc)

    def _migrate_cycle_id(self, symbol, day, broker, opened_at):
        # 旧版外部发布的退出标记与持仓周期同寿命。本次开仓之前的标记不沿用。
        previous = self.get('decision') or {}
        for record in previous.get('next_exits', []):
            if (record['symbol'] == symbol and record['trade_date'].replace('-', '') >= str(day)
                    and datetime.fromisoformat(previous['decision_cutoff'].replace('Z', '+00:00')) >= opened_at):
                return record['cycle_id']
        return self._cycle_id(symbol, day, broker)

    def cycles(self, snapshot):
        """由已核对的券商持仓及本策略开仓成交恢复持仓周期。未知结果或开仓时刻阻断求值。"""
        from guanheng_strategy_v1 import PositionCycle

        if not self.reconcile(snapshot):
            raise ValueError("等待原委托核对后再读取持仓周期")
        owned = self.get('owned') or {}
        openings = self.get('cycle_orders') or {}
        cycles = []
        with self.db:
            for symbol in self.symbols:
                qty = owned.get(symbol, 0)
                cycle_id, opened_at = None, None
                if qty:
                    if symbol in openings:
                        day, broker, cycle_id = openings[symbol]
                        opened_at = self._opened_at(snapshot, symbol, day, broker)
                    else:
                        day, broker = self._legacy_opening(symbol, qty)
                        opened_at = self._opened_at(snapshot, symbol, day, broker)
                        cycle_id = self._migrate_cycle_id(symbol, day, broker, opened_at)
                        openings[symbol] = [day, broker, cycle_id]
                        self.put('cycle_orders', openings)
                evidence = [self.identity_hash, symbol, qty, cycle_id, opened_at.isoformat() if opened_at else None]
                source = sha256(json.dumps(evidence).encode()).hexdigest()
                cycles.append(PositionCycle(symbol, 'held' if qty else 'flat', qty, source, cycle_id, opened_at))
        return tuple(cycles)

    def _cycle_id(self, symbol, day, broker):
        return sha256(json.dumps([self.identity_hash, symbol, day, broker]).encode()).hexdigest()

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
                if f.side != side:
                    raise ValueError("逐笔成交方向与原委托冲突")
                self._record_fill(f, day)
            qty = self.db.execute('SELECT COALESCE(SUM(qty),0) FROM fills WHERE day=? AND symbol=? AND broker=?',
                                  (day,symbol,broker)).fetchone()[0]
            if qty != order.filled_quantity or qty > abs(end-start):
                return False
            owned[symbol] = start + (qty if side == 1 else -qty)
            if actual != owned:
                return False
            # 首次成交开周期，全部售出结束周期。持仓、开仓归属与意图终态同时落盘。
            if qty and (start == 0 or owned[symbol] == 0):
                openings = self.get('cycle_orders') or {}
                if start == 0:
                    openings[symbol] = [day, broker, self._cycle_id(symbol, day, broker)]
                else:
                    openings.pop(symbol, None)
                self.put('cycle_orders', openings)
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
