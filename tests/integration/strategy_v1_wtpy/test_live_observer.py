"""只读 CTA 的合成当时可见输入；上下文故意只公开行情读取，杜绝目标提交。"""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'strategies/strategy_v1_wtpy'))
from guanheng_strategy_v1 import RetainedInput, evaluate_current_view
from guanheng_strategy_v1.role_profile import KC_SYMBOL
from observe import ResonanceObserver, wt_symbol


class ObserverContext:
    is_backtest = False

    def __init__(self, request):
        self.day, self.minute = 20240422, 1511
        self.series = {}
        self.prepared = []
        for row in request['history']['observations']:
            code = wt_symbol(row['symbol'])
            self.series.setdefault(code,[]).append(dict(
                date=int(row['trade_date'].replace('-','')), open=row['open'], high=row['high'], low=row['low'],
                close=row['close'], volume=100*row['volume'], turnover=row['amount']))

    def stra_prepare_bars(self,*args,**kwargs):
        self.prepared.append((args,kwargs))

    def stra_get_bars(self,code,period,count):
        return SimpleNamespace(ndarray=self.series[code][-count:])

    def stra_get_date(self):
        return self.day

    def stra_get_time(self):
        return self.minute


class ObserverTest(unittest.TestCase):
    def setUp(self):
        original = ROOT/'strategies/strategy_v1_wtpy/model_examples/INPUT.json'
        self.input = json.loads(original.read_text().replace('589000.SH', KC_SYMBOL))['cases'][0]['request']
        self.clock = datetime.fromisoformat(self.input['decision_cutoff'].replace('Z','+00:00'))
        self.results,self.issues = [],[]
        self.observer = ResonanceObserver(lambda:self.input,self.results.append,self.issues.append,
                                          volume_unit='lot',clock=lambda:self.clock)
        self.ctx = ObserverContext(self.input)
        self.observer.on_init(self.ctx)

    def test_current_target_exit_ownership_and_repeat(self):
        expected = evaluate_current_view(RetainedInput.from_dict(self.input)).to_dict()
        self.observer.on_calculate(self.ctx)
        self.assertEqual(len(self.results),1,self.issues)
        self.assertEqual((self.results[0]['targets'],self.results[0]['next_exits']),
                         (expected['targets'],expected['next_exits']))
        self.assertEqual([e['symbol'] for e in expected['next_exits']],['510050.SH'])
        self.assertEqual(self.ctx.prepared,[(('SSE.ETF.510300','m1',1),{'isMain':True})])
        self.observer.on_calculate(self.ctx)
        self.assertEqual(len(self.results),1)
        self.clock += timedelta(seconds=1)
        self.input['decision_cutoff'] = self.clock.isoformat()
        self.observer.on_calculate(self.ctx)
        self.assertEqual(self.issues.pop(),'exit_checkpoint_missing')
        self.input['previous_exits'] = expected['next_exits']
        self.observer.on_calculate(self.ctx)
        self.assertEqual(len(self.results),2,self.issues)
        self.assertEqual(self.results[-1]['next_exits'],expected['next_exits'])

    def test_next_session_and_restart_use_owner_cycle_checkpoint(self):
        self.observer.on_calculate(self.ctx)
        first = self.results[-1]
        self.clock += timedelta(days=1)
        self.ctx.day = 20240423
        self.input.update(decision_cutoff=self.clock.isoformat(),cycles_captured_at=self.clock.isoformat(),
                          cycles_valid_until=(self.clock+timedelta(seconds=30)).isoformat(),
                          previous_exits=first['next_exits'])
        self.observer.on_calculate(self.ctx)
        self.assertFalse(self.issues)
        second = self.results[-1]
        self.assertEqual(second['next_exits'],first['next_exits'])
        # 新的 WtEngine 上下文从当时的持仓周期与退出记录恢复观察。
        restarted = ResonanceObserver(lambda:self.input,self.results.append,self.issues.append,
                                      volume_unit='lot',clock=lambda:self.clock)
        restarted.on_init(self.ctx)
        restarted.on_calculate(self.ctx)
        self.assertEqual(self.results[-1]['input_sha256'],second['input_sha256'])
        self.assertEqual(self.results[-1]['targets'],second['targets'])
        self.assertFalse(self.issues)

    def test_native_price_mismatch_and_expired_position_skip_decision(self):
        self.ctx.series['SSE.ETF.510300'][-1]['close'] += 1
        self.observer.on_calculate(self.ctx)
        self.assertEqual(self.issues,['wt_history_mismatch'])
        self.clock += timedelta(hours=1)
        self.observer.on_calculate(self.ctx)
        self.assertEqual(self.issues[-1],'input_outside_validity')
        self.assertFalse(self.results)
