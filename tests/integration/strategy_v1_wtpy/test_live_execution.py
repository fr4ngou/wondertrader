"""离线执行回归；模拟账户只记录意图、回报和持仓。"""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as Row
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'strategies/strategy_v1_wtpy'))
from live_execution import Execution, quantities


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.symbol = '510300.SH'
        self.identity = dict(symbols=[self.symbol],capital='1000',fee_reserve_cny='1')
        self.journal = Execution(self.directory,self.identity)
        self.addCleanup(lambda: self.journal.close())
        self.prices = {self.symbol: '2'}
        self.decision = dict(configuration_sha256='c'*64, source_allocation_date='2026-12-04',targets={self.symbol:.8},decision_cutoff='2026-12-04T02:00:00+00:00',input_sha256='a'*64)
        self.snap = dict(positions={},assets='1000',cash='1000',day=20261204,
                         working=False,lookup=lambda *args:None,fills=[],boundary=0)
        self.calls = []

    def submit(self, *args):
        self.calls.append(args)

    def plan(self):
        self.journal.plan(self.decision,{self.symbol:0},self.prices,self.snap)

    def dispatch(self):
        self.journal.dispatch(self.snap,self.prices,self.submit)

    def test_timeout_restart_partial_and_duplicate_fills(self):
        self.plan()
        def timeout(*args):
            self.submit(*args)
            raise TimeoutError()
        with self.assertRaises(TimeoutError):
            self.journal.dispatch(self.snap,self.prices,timeout)
        self.journal.close()
        self.journal = Execution(self.directory,self.identity)
        self.dispatch()
        self.assertEqual(len(self.calls),1)
        instr = Row(stock_code=self.symbol)
        order = Row(side=1,ordered_quantity=400,instrument=instr,filled_quantity=100,status=3)
        self.snap.update(positions={self.symbol:(100,0)},lookup=lambda *a:('broker',order), working=True)
        self.dispatch()
        fill = lambda n,q:Row(execution_id=n,side=1,broker_order_id='broker',instrument=instr,quantity=q,price='2')
        self.snap.update(working=False,fills=[fill('a',100),fill('b',300),fill('b',300)])
        order.status, order.filled_quantity = 4, 400
        self.dispatch()  # 终态先于持仓到达。
        self.assertIsNone(self.journal.get('owned'))
        self.snap.update(positions={self.symbol:(400,0)})
        self.dispatch()
        self.assertEqual(self.journal.get('owned'),{self.symbol:400})
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.journal.db.execute('select count(*) from fills').fetchone()[0],2)
        self.decision.update(targets={self.symbol:0},decision_cutoff='2026-12-04T03:00:00+00:00')
        self.journal.plan(self.decision,{self.symbol:400},self.prices,self.snap)
        self.dispatch()
        self.assertEqual(len(self.calls),1)  # T+1 未可卖。
        self.snap['positions'][self.symbol] = (400,400)
        self.dispatch()
        self.assertEqual(self.calls[-1][1],-400)

    def test_external_position_and_working_order_block(self):
        self.snap['positions'] = {self.symbol:(100,100)}
        with self.assertRaises(ValueError):
            self.plan()
        self.snap.update(positions={},working=True)
        with self.assertRaises(ValueError):
            self.plan()
        self.assertFalse(self.calls)

    def test_budget_and_board_lots(self):
        self.assertEqual(quantities({self.symbol:'0.8'},self.prices,'999'),{self.symbol:300})
        self.plan()
        self.snap['cash'] = '800'
        self.dispatch()
        self.assertFalse(self.calls)

    def test_warmup_does_not_liquidate(self):
        self.decision.update(source_allocation_date=None, targets={self.symbol:0})
        with self.assertRaisesRegex(ValueError, "权重"):
            self.plan()
        self.assertIsNone(self.journal.get('targets'))

    def test_duplicate_input_and_conflict(self):
        self.plan()
        self.plan()
        self.decision['input_sha256'] = 'b'*64
        with self.assertRaises(ValueError):
            self.plan()
