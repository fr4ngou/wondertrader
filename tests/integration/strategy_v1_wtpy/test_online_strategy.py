"""用八证券合成行情和券商替身驱动实际在线入口，覆盖决策、成交、重启及数据缺口。"""
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3
from pathlib import Path
import tempfile
from types import SimpleNamespace as Row
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "strategies/strategy_v1_wtpy"))
from guanheng_strategy_v1 import RetainedConfig, SYMBOLS
import run_strategy
from live_account import Broker
from live_execution import Execution
from observe import wt_symbol, SHANGHAI


class Clock(datetime):
    stamp = None

    @classmethod
    def now(cls, tz=None):
        return cls.stamp.astimezone(tz)


class OnlineTest(unittest.TestCase):
    def setUp(self):
        Clock.stamp = datetime(2024, 4, 23, 10, tzinfo=SHANGHAI)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.session_day = Clock.stamp.date()
        self.days = []
        day = self.session_day
        while len(self.days) < 115:
            if day.weekday() < 5:
                self.days.append(day)
            day -= timedelta(days=1)
        self.days.reverse()
        self.history_calls = []
        self.calendar_calls = []
        self.orders = []
        self.symbol = '510500.SH'
        self.gap = False
        self.snap = dict(positions={}, assets='10000', cash='10000', day=20240423, working=False,
                         lookup=lambda *args: None, fills=[], boundary=0)
        self.identity = dict(symbols=sorted(SYMBOLS), capital='10000', fee_reserve_cny='5')
        self.broker = Row(snapshot=self.snapshot, daily_bars=self.bars, trading_days=self.calendar)
        self.ctx = Row(stra_sub_ticks=lambda code: None, stra_get_date=lambda: 20240423,
                       stra_get_time=lambda: Clock.stamp.hour * 100 + Clock.stamp.minute,
                       stra_get_sessinfo=lambda code: Row(isInTradingTime=lambda *args: True),
                       stra_buy=lambda *args: self.orders.append(args) or [1])
        self.journal = None
        self.addCleanup(lambda: self.journal and self.journal.close())
        self.start()

    def start(self):
        if self.journal:
            self.journal.close()
        self.journal = Execution(self.directory, self.identity)
        self.algo = run_strategy.Online(self.journal, self.broker, RetainedConfig('test', .8), 15, clock=lambda: Clock.stamp)
        self.algo.on_init(self.ctx)
        self.algo.on_channel_ready(self.ctx)

    def snapshot(self, day):
        self.assertEqual(day, self.snap['day'])
        ms = int(Clock.stamp.timestamp() * 1000)
        return dict(self.snap, oldest_ms=ms - 200, newest_ms=ms - 100)

    def calendar(self, start, end):
        self.calendar_calls.append((start, end))
        return tuple(d for d in self.days if start <= d < end)

    def bars(self, symbol, start, end, adjustment):
        self.history_calls.append((symbol, adjustment, start, end))
        self.assertLessEqual(end, self.session_day)
        rows = []
        for day in self.days:
            if not start <= day < end:
                continue
            if self.gap and day == self.days[-2] and symbol == self.symbol:
                continue
            trigger = symbol == self.symbol and day == self.days[-2]
            ratio = .5 if adjustment == 'front_ratio' and day < self.days[15] else 1.
            rows.append(Row(trading_day=int(day.strftime('%Y%m%d')), open=100 * ratio, high=101 * ratio,
                            low=(89 if trigger else 99) * ratio, close=(90 if trigger else 100) * ratio,
                            volume=4000 if trigger else 1000, amount=400000 if trigger else 100000))
        return f'mock-{symbol}-{adjustment}', rows

    def ticks(self):
        for s in SYMBOLS:
            self.algo.on_tick(self.ctx, wt_symbol(s), dict(action_date=20240423, price=4,
                action_time=int(Clock.stamp.strftime('%H%M%S')) * 1000))

    def test_target_fill_and_restart_without_file(self):
        self.ticks()
        self.assertEqual(len(self.orders), 1, self.algo.last_issue)
        symbol, price, qty, tag = self.orders[0]
        self.assertEqual((symbol, price, tag), (wt_symbol(self.symbol), 4., 'resonance_v1'))
        self.assertGreater(qty, 0)
        self.assertEqual(len(self.history_calls), 16)
        self.assertEqual(self.journal.get('decision')['analysis_source_kind'], 'qmt-proxy-front-ratio')
        self.start()  # 已发出但尚无券商终态，重启不能再发。
        Clock.stamp += timedelta(minutes=1)
        self.ticks()
        self.assertEqual(len(self.orders), 1)
        instr = Row(stock_code=self.symbol)
        fill = Row(broker_order_id='b1', instrument=instr, execution_id='f1', side=1,
                   executed_at_ms=int(Clock.stamp.timestamp()*1000), quantity=qty, price='4')
        order = Row(side=1, ordered_quantity=qty, filled_quantity=qty, status=4, instrument=instr)
        self.snap.update(lookup=lambda *args: ('b1', order), fills=[fill, fill], positions={self.symbol: (qty, 0)})
        Clock.stamp += timedelta(minutes=1)
        self.ticks()
        self.assertEqual(self.journal.get('owned')[self.symbol], qty)
        cycles = self.journal.cycles(self.snapshot(20240423))
        self.assertEqual(next(c for c in cycles if c.symbol == self.symbol).opened_at.timestamp() * 1000, fill.executed_at_ms)
        self.assertEqual(self.journal.get('decision')['decision_cutoff'][:16], '2024-04-23T02:02')
        Clock.stamp += timedelta(minutes=1)
        self.ticks()
        self.assertEqual(len(self.history_calls), 32)  # 同一进程当日复用，重启重新核验。
        self.start()
        Clock.stamp += timedelta(minutes=1)
        self.ticks()
        self.assertEqual(self.journal.cycles(self.snapshot(20240423)), cycles)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(len(set(self.calendar_calls)), 1)
        self.assertFalse(list(self.directory.glob('*.json')))

    def test_account_queries_are_from_paired_proxy(self):
        broker = Broker.__new__(Broker)
        broker.binding, broker.source, broker.timeout, broker.freshness = 'binding', 'source', 2, 15
        broker.messages = Row(AccountRequest=Row, AccountListRequest=Row)
        broker.state_db = self.directory / 'commands.sqlite'
        with closing(sqlite3.connect(broker.state_db)) as db:
            db.execute('CREATE TABLE commands(id BLOB)')
        stamp = int(Clock.stamp.timestamp() * 1000)
        obs = Row(binding_id='binding', source_id='source', trading_day=20240423, observed_at_ms=stamp)
        info = Row(observation=obs, next_page_token=b'')
        calls = []

        def reply(method, **fields):
            def get(req, timeout):
                self.assertEqual(req.binding_id, broker.binding)
                calls.append(method)
                return Row(**fields)
            return get

        broker.api = Row(GetAccount=reply('资金', observation=obs, HasField=lambda key: True,
                                          available_cash='10000', total_assets='10000'),
                         ListPositions=reply('持仓', info=info, positions=[]),
                         ListOrders=reply('委托', info=info, orders=[]),
                         ListFills=reply('成交', info=info, fills=[]))
        self.broker.snapshot = broker.snapshot
        with patch('live_account.time.time_ns', return_value=stamp * 1000000):
            obs.source_id = 'another-proxy'
            self.ticks()
            self.assertIn('其他配对', self.algo.last_issue)
            self.assertFalse(self.orders)
            obs.source_id = broker.source
            Clock.stamp += timedelta(minutes=1)
            obs.observed_at_ms += 60_000
            with patch('live_account.time.time_ns', return_value=obs.observed_at_ms * 1000000):
                self.ticks()
            self.assertEqual(calls, ['资金', '资金', '持仓', '委托', '成交'])
            self.assertEqual(len(self.orders), 1, self.algo.last_issue)

    def test_missing_bar_retries_without_partial_decision(self):
        self.gap = True
        self.ticks()
        self.assertIn('覆盖', self.algo.last_issue)
        self.assertFalse(self.orders)
        self.assertIsNone(self.journal.get('decision'))
        self.gap = False
        Clock.stamp += timedelta(minutes=1)
        self.ticks()
        self.assertEqual(len(self.orders), 1, self.algo.last_issue)
