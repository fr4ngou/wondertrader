"""用合成行情驱动真实八 ETF 求值与 wtpy 回调，验证重启不会重复提交。"""
from datetime import datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_live_observer import ObserverContext, ROOT
from guanheng_strategy_v1 import SYMBOLS
from guanheng_strategy_v1.role_profile import KC_SYMBOL
import run_strategy
from live_execution import Execution
from observe import wt_symbol, SHANGHAI


class Clock(datetime):
    stamp = datetime(2024,4,23,10,tzinfo=SHANGHAI)

    @classmethod
    def now(cls, tz=None):
        return cls.stamp.astimezone(tz)


class OnlineTest(unittest.TestCase):
    def test_quote_to_confirmed_fill_and_restart(self):
        example = ROOT/'strategies/strategy_v1_wtpy/model_examples/INPUT.json'
        request = json.loads(example.read_text().replace('589000.SH',KC_SYMBOL))['cases'][0]['request']
        request.update(decision_cutoff='2024-04-23T02:00:00Z',cycles_captured_at='2024-04-23T01:59:50Z',
                       cycles_valid_until='2024-04-23T02:03:00Z')
        for cycle in request['cycles']:
            cycle.update(quantity=0,status='flat',opened_at=None,cycle_id=None)
        ctx = ObserverContext(request)
        ctx.day, ctx.minute = 20240423, 1000
        ctx.stra_sub_ticks = lambda code: None
        ctx.stra_get_sessinfo = lambda code: SimpleNamespace(isInTradingTime=lambda t,strict: t == 1000)
        orders = []
        def buy(code,price,qty,tag):
            orders.append((code,price,qty,tag))
            return [1]
        ctx.stra_buy = buy
        symbol = '510300.SH'
        snapshot = dict(positions={},assets='10000',cash='10000',day=ctx.day,working=False,
                        oldest_ms=Clock.stamp.timestamp()*1000, lookup=lambda *a:None, fills=[], boundary=0)
        broker = SimpleNamespace(snapshot=lambda day:snapshot)
        identity = dict(symbols=sorted(SYMBOLS),capital='10000',fee_reserve_cny='5')
        with tempfile.TemporaryDirectory() as temp, patch.object(run_strategy,'datetime',Clock):
            path = Path(temp)
            source = path/'input.json'
            source.write_text(json.dumps(request))
            def tick_after_start():
                journal = Execution(path,identity)
                try:
                    algo = run_strategy.Online(journal,broker,source,15,'lot')
                    algo.observer.clock = Clock.now
                    algo.on_init(ctx)
                    algo.on_channel_ready(ctx)
                    for s in SYMBOLS:
                        algo.on_tick(ctx,wt_symbol(s),dict(action_date=ctx.day,action_time=100000000,price=4))
                    return journal.get('owned')
                finally:
                    journal.close()

            tick_after_start()
            self.assertEqual(orders,[(wt_symbol(symbol),4.,500,'resonance_v1')])
            tick_after_start()  # 已受理、未收到关联委托。
            self.assertEqual(len(orders),1)
            instrument = SimpleNamespace(stock_code=symbol)
            fill = SimpleNamespace(broker_order_id='b1',instrument=instrument,execution_id='f1',
                                   side=1,quantity=500,price='4')
            order = SimpleNamespace(side=1,ordered_quantity=500,filled_quantity=500,status=4,instrument=instrument)
            snapshot.update(lookup=lambda *args:('b1',order),fills=[fill,fill],positions={symbol:(500,0)})
            self.assertEqual(tick_after_start()[symbol],500)
            self.assertEqual(len(orders),1)
