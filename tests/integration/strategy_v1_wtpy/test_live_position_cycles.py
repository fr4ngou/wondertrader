"""使用模拟成交记录检验持仓周期的时间、所有权、旧日志迁移和重启。"""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'strategies/strategy_v1_wtpy'))
from live_execution import Execution


class PositionCycleTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.symbol = '510300.SH'
        self.identity = dict(symbols=[self.symbol], capital='10000', fee_reserve_cny='5')
        self.journal = Execution(self.root, self.identity)
        self.addCleanup(lambda: self.journal.close())
        self.stamp = int(datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)
        self.snapshot = dict(day=20261204, positions={}, working=False, fills=[], boundary=0)
        self.instrument = SimpleNamespace(stock_code=self.symbol)

    def restart(self):
        self.journal.close()
        self.journal = Execution(self.root, self.identity)

    def settle(self, start, end, broker, times):
        side = 1 if end > start else 2
        fills = [SimpleNamespace(execution_id=f'{broker}-{i}', broker_order_id=broker,
                                 instrument=self.instrument, side=side, quantity=100, price='3.55',
                                 executed_at_ms=stamp) for i, stamp in enumerate(times)]
        order = SimpleNamespace(side=side, instrument=self.instrument, status=4,
                                ordered_quantity=abs(end - start), filled_quantity=abs(end - start))
        self.snapshot.update(positions={self.symbol: (end, end)}, fills=fills + fills,
                             lookup=lambda *args: (broker, order))
        with self.journal.db:
            self.journal.db.execute('INSERT INTO intents(symbol,start_qty,end_qty,day,native_boundary) '
                                    'VALUES(?,?,?,?,?)', (self.symbol, start, end, self.snapshot['day'], 0))
        self.assertTrue(self.journal.reconcile(self.snapshot))

    def test_restart_and_new_cycle_after_closing(self):
        self.assertEqual(self.journal.cycles(self.snapshot)[0].status, 'flat')
        self.settle(0, 200, 'b1', [self.stamp + 1000, self.stamp])
        opening = self.journal.cycles(self.snapshot)[0]
        self.assertEqual(opening.opened_at.timestamp() * 1000, self.stamp)
        self.settle(200, 300, 'b2', [self.stamp + 2000])
        self.restart()
        grown = self.journal.cycles(self.snapshot)[0]
        self.assertEqual((grown.cycle_id, grown.opened_at), (opening.cycle_id, opening.opened_at))
        self.settle(300, 100, 'b3', [self.stamp + 3000, self.stamp + 4000])
        self.assertEqual(self.journal.cycles(self.snapshot)[0].cycle_id, opening.cycle_id)
        self.settle(100, 0, 'b4', [self.stamp + 5000])
        self.assertIsNone(self.journal.cycles(self.snapshot)[0].cycle_id)
        self.settle(0, 100, 'b5', [self.stamp + 6000])
        self.assertNotEqual(self.journal.cycles(self.snapshot)[0].cycle_id, opening.cycle_id)

    def test_old_database_enriches_confirmed_fills_and_preserves_exit(self):
        self.settle(0, 100, 'b1', [self.stamp])
        # 模拟旧版的八列 fills 表及当时外部事实拥有者的周期身份。
        self.journal.close()
        with closing(sqlite3.connect(self.root / 'strategy.sqlite')) as db, db:
            db.execute('ALTER TABLE fills DROP COLUMN executed_at_ms')
            db.execute("DELETE FROM state WHERE key='cycle_orders'")
        self.journal = Execution(self.root, self.identity)
        with self.journal.db:
            self.journal.put('decision', dict(decision_cutoff='2026-12-07T02:00:00+00:00',
                next_exits=[dict(symbol=self.symbol, trade_date='2026-12-04', cycle_id='old-cycle')]))
        actual = self.snapshot['fills']
        self.snapshot['fills'] = []
        with self.assertRaisesRegex(ValueError, '券商时间'):
            self.journal.cycles(self.snapshot)
        self.snapshot['fills'] = actual
        cycle = self.journal.cycles(self.snapshot)[0]
        self.assertEqual(cycle.cycle_id, 'old-cycle')
        self.restart()
        self.snapshot.update(day=20261207, fills=[])
        self.assertEqual(self.journal.cycles(self.snapshot)[0], cycle)

    def test_missing_timestamp_not_substituted_by_later_fill_or_wall_clock(self):
        self.settle(0, 200, 'b1', [None, self.stamp + 2000])
        with self.assertRaisesRegex(ValueError, '券商时间'):
            self.journal.cycles(self.snapshot)
        self.snapshot['fills'][0].executed_at_ms = self.stamp
        self.assertEqual(self.journal.cycles(self.snapshot)[0].opened_at.timestamp() * 1000, self.stamp)
