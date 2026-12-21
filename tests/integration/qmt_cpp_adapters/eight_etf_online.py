"""合成八 ETF 行情和券商账户，验证在线 CTA 实际模型、目标提交及恢复。"""
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json

from eight_etf_cta import ROOT, Market, SH, write_history, write_market_config
sys.path.insert(0, str(ROOT/'strategies/strategy_v1_wtpy'))
from wtpy import WTSBarStruct
from launch_settings import effective_settings
from history.bars import Bar, day_number, from_day
from history.factors import SNAPSHOT, adjust_prices
from native_history import EtfLiveHistoryLoader, FactorInput, factor_archive, saved_calendar
from proxy.exchange_calendar import load_calendar
from online import Online, wt_symbol, SYMBOLS
from online_guard import ExecutionGuard, check_recovery
from run import Journal
from host.adapters import MemberOrderPort

now = datetime(2024, 9, 10, 10, 0, 2, tzinfo=SH)


def as_rows(bars):
    return [dict(date=b.date, open=b.open, high=b.high, low=b.low,
                 close=b.close, volume=b.vol, turnover=b.money) for b in bars]


class MockDataHelper:
    def __init__(self):
        self.series = {}

    def store_bars(self, path, bars, count, period):
        assert period == 'd' and count == len(bars)
        Path(path).touch()
        self.series[path] = as_rows(bars)
        return True

class Context:
    def __init__(self, helper, storage, calendar, first, factors):
        self.helper, self.storage, self.calendar = helper, storage, calendar
        self.first, self.factors = first, factors
        self.sent = []
        self.positions = {}
        self.requests = set()
        self.query_count = 0
        self.tick_codes = {}

    def stra_get_date(self):
        return int(now.strftime('%Y%m%d'))

    def stra_get_time(self):
        return int((now+timedelta(minutes=1)).strftime('%H%M'))

    def stra_get_fund_data(self, flag):
        assert flag == 0
        return 0

    def stra_sub_ticks(self, code):
        self.tick_codes[code.rstrip('-+')] = code

    def stra_get_bars(self, code, period, count):
        self.stra_sub_ticks(code)
        assert period == 'd1'
        self.requests.add(code)
        self.query_count += 1
        raw = code.rstrip('-+')
        exchange, _, product_code = raw.partition('.')
        _, symbol = product_code.split('.')
        path = self.storage/'history/his/day'/exchange/(symbol+'.dsb')
        through = now.date() - timedelta(days=now.hour < 15)
        target = [day_number(day) for day in self.calendar(self.first, through)]
        by_date = {r['date']: r for r in self.helper.series.get(str(path), ())}
        if any(day not in by_date for day in target):
            return None
        transform = (adjust_prices(self.factors[exchange][product_code], forward=code.endswith('-'))
                     if code != raw else lambda bar: bar)
        rows = []
        for day in target[-count:]:
            row = by_date[day]
            bar = transform(Bar(datetime.combine(from_day(day), time.min, SH),
                                *(row[k] for k in ('open', 'high', 'low', 'close', 'volume', 'turnover'))))
            rows.append(dict(date=day, open=bar.open, high=bar.high, low=bar.low,
                             close=bar.close, volume=bar.volume, turnover=bar.amount))
        return SimpleNamespace(ndarray=rows)

    def stra_get_position(self, code):
        return self.positions.get(code, 0)

    def stra_set_position(self, code, target, tag):
        self.sent.append((code, target, tag))


class Account:
    freshness = 30
    positions = {}
    fills = {}
    working = False

    def snapshot(self, day):
        stamp = int(now.timestamp()*1000)
        return dict(positions=self.positions, cash=Decimal('900000'), assets=Decimal('1000000'),
                    working=self.working, oldest_ms=stamp, newest_ms=stamp, fills=self.fills)


def main():
    global now
    market, helper, account = Market(), MockDataHelper(), Account()
    with TemporaryDirectory() as tmp, sqlite3.connect(':memory:') as db:
        folder = Path(tmp)
        journal = Journal(db)
        settings = effective_settings()
        settings['parameters']['capital'] = 500000
        instruments = settings['instruments']
        today = now.date()
        first = today - timedelta(days=365)
        next_day = today + timedelta(days=1)
        shared, storage = write_market_config(folder, first, next_day, instruments, dict(online='mock', backtest='mock'))
        calendar_doc = load_calendar(json.loads(shared.read_bytes())['calendar_file'])
        calendar, _ = saved_calendar(calendar_doc)
        factors = FactorInput(factor_archive(storage), instruments, int(today.strftime('%Y%m%d')))
        ctx = Context(helper, storage, calendar, first, factors.document)

        def strategy():
            return Online(settings['parameters'], ExecutionGuard(account, calendar=calendar), journal, clock=lambda: now)
        def bind(member, group, submit):
            channel = SimpleNamespace(group=group, state=lambda: day, lock=RLock(), submit=submit,
                                      launch=SimpleNamespace(enabled=True),
                                      expected=dict(active_trade_route='local_paper', paper_ledger_generation='test',
                                                    source_id='test', binding_id='test'))
            member.bind_host(MemberOrderPort(channel, 'test', instruments, 100, lambda: True, lambda: True))
            return channel
        def tick(strat):
            for sym in SYMBOLS:
                strat.on_tick(ctx, wt_symbol(sym), dict(price=9 if sym=='510500.SH' else 10,
                    action_date=ctx.stra_get_date(),action_time=int(now.strftime('%H%M%S'))*1000))
        market.omit = today - timedelta(days=1)
        write_history(helper, WTSBarStruct, market, storage, instruments, first, today)
        missing = strategy()
        tick(missing)
        assert '缺少' in missing.last_error and not ctx.sent
        attempts = ctx.query_count
        tick(missing)
        assert ctx.query_count == attempts
        market.omit = None
        write_history(helper, WTSBarStruct, market, storage, instruments, first, today)
        st = strategy()
        check_recovery(folder, journal.read(), account.snapshot(0))
        tick(st)
        st.calculate(ctx)
        assert ctx.requests == {code + suffix for code in instruments for suffix in ('', '-')}
        assert set(ctx.tick_codes.values()) == set(instruments)
        assert not ctx.sent and not journal.read()
        now += timedelta(minutes=1)
        st.execution_enabled = True
        st.heartbeat = Mock(callback_lock=st.callback_lock)
        st.heartbeat.stop.is_set.return_value = False
        st.heartbeat.allow_write.return_value = False
        tick(st)
        st.heartbeat.allow_write.assert_called_once()
        assert not ctx.sent and not journal.read()
        now += timedelta(minutes=1)
        st.heartbeat.allow_write.return_value = True
        tick(st)
        assert not st.last_error, st.last_error
        assert len(ctx.sent) == 1 and ctx.sent[0][:2] == (wt_symbol('510500.SH'), 11100), ctx.sent
        assert journal.read()['targets'] == {'510500.SH':11100}
        account.working = True
        try:
            check_recovery(folder, journal.read(), account.snapshot(0))
        except ValueError:
            pass
        else:
            raise AssertionError('未结委托未阻止重启')
        now += timedelta(minutes=1)
        account.fills = {'510500.SH': [now-timedelta(seconds=5)]}
        tick(st)
        assert '510500.SH' in journal.read()['opened']
        assert len(ctx.sent) == 1 and st.last_error
        account.working = False
        account.positions = {'510500.SH': (11100, 0)}
        account.fills = {'510500.SH': [now-timedelta(seconds=5)]}
        account.fills.clear()
        ctx.positions[wt_symbol('510500.SH')] = 11100
        native = dict(positions=[dict(code=wt_symbol('510500.SH'),volume=11100)])
        for rel in ('portfolio/datas.json','stradata/resonance_v1.json'):
            path = folder/'generated'/rel
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(json.dumps(native))
        check_recovery(folder, journal.read(), account.snapshot(0))
        resumed = strategy()
        resumed.execution_enabled = True
        tick(resumed)
        assert not resumed.last_error, resumed.last_error
        assert '510500.SH' in journal.read()['opened'] and len(ctx.sent)==1
        now += timedelta(minutes=1)
        account.positions['510500.SH'] = (11100,11100)
        for s in SYMBOLS:
            resumed.on_tick(ctx, wt_symbol(s), dict(price=12, action_date=ctx.stra_get_date(),
                            action_time=int(now.strftime('%H%M%S'))*1000))
        assert len(ctx.sent) == 1 and not resumed.last_error
        # 成员已实现利润 10 万元。应按 60 万元权益计算，不使用原生 WT 理论资金。
        from account_allocation import Allocation
        from threading import RLock
        with sqlite3.connect(':memory:') as private:
            member = strategy()
            member.journal = Journal(private)
            group = Allocation(':memory:', {'id':'mock'}, lambda *_: 0, ['510500.SH'])
            def observe():
                return dict(identity={'id':'mock'}, available=500000000, positions={}, working=False,
                            frozen=0, day=ctx.stra_get_date(), sellable={})
            group.start({'test':'500000'}, observe)
            day = ctx.stra_get_date()
            buy = group.prepare('buy', '510500.SH', day, 10000, {'test':10000}, observe)
            group.apply(buy['command_id'], day, '510500.SH', 1, execution='b', quantity=10000, price=10000, executed_ms=int(now.timestamp()*1000))
            group.apply(buy['command_id'], day, '510500.SH', 1, terminal=10000)
            sell = group.prepare('sell', '510500.SH', day, 20000, {'test':0},
                lambda: dict(observe(), available=400000000, positions={'510500.SH':10000}, sellable={'510500.SH':10000}))
            group.apply(sell['command_id'], day, '510500.SH', 2, execution='s', quantity=10000, price=20000)
            group.apply(sell['command_id'], day, '510500.SH', 2, terminal=10000)
            channel = bind(member, group, Mock())
            with patch.object(member, 'allocated_proof', return_value=None):
                tick(member)
                assert member.minute is None and not channel.submit.called
            tick(member)
            assert not member.last_error, member.last_error
            assert channel.submit.call_args.args[-1] == {'test':13300}
            with patch.object(member, 'clock', return_value=now.replace(hour=14, minute=57)), \
                    patch.object(member, 'daily') as daily:
                tick(member)
                daily.assert_not_called()
            assert len(ctx.sent) == 1
            group.close()
        # 只接管一部分，另外的账户留存不能计入成员权益或生成卖单。
        with sqlite3.connect(':memory:') as private:
            member = strategy()
            member.journal = Journal(private)
            group = Allocation(':memory:', {'id':'mock'}, lambda *_: 0)
            seeds = {'test':'410000'}
            obs = dict(observe(), positions={'510500.SH':12000, '000001.SZ':500},
                       sellable={'510500.SH':12000, '000001.SZ':500})
            scope = dict(instruments=instruments)
            baseline = group.inventory(obs, seeds, scope)['baseline']
            choice = dict(scope, baseline=baseline, quantities={'test':{'510500.SH':10000}})
            group.start(seeds, lambda: obs, inventory=choice, baseline=baseline,
                        marks={'510500.SH':9000}, stamp=int(now.timestamp()*1000)-5000)
            channel = bind(member, group, Mock())
            tick(member)
            assert not member.last_error, member.last_error
            assert channel.submit.call_args.args[-1] == {'test':11100}
            assert len(ctx.sent) == 1
            group.close()
        # 零股持仓无法整户清零时，记录跳过并继续提交后续可执行标的；买单费用按整单费率+按笔预留计算。
        from account_ledger import cumulative_fee
        from proxy.paper_config import DEFAULTS
        with sqlite3.connect(':memory:') as private:
            member = strategy()
            member.journal = Journal(private)
            rule_fee = lambda gross, sym, side: cumulative_fee(gross, DEFAULTS)
            group = Allocation(':memory:', {'id':'mock'}, rule_fee)
            seeds = {'test':'410000'}
            # 账户持有 510300.SH 150 股（成员仅接管 50 股零股，整户余 100 股不可清零股），目标模型在 510500.SH 建仓。
            obs = dict(observe(), positions={'510300.SH':150}, sellable={'510300.SH':150})
            scope = dict(instruments=instruments)
            baseline = group.inventory(obs, seeds, scope)['baseline']
            choice = dict(scope, baseline=baseline, quantities={'test':{'510300.SH':50}})
            group.start(seeds, lambda: obs, inventory=choice, baseline=baseline,
                        marks={'510300.SH':10000}, stamp=int(now.timestamp()*1000)-5000)
            attempts = []
            def fake_submit(decision, sym, d, px, tgt, **kw):
                attempts.append((sym, tgt, kw.get('extra_reserve')))
                adjusted, _ = group.executable_targets(sym, d, px, tgt, obs, extra_reserve=kw.get('extra_reserve', 0))
                return bool(adjusted)
            channel = bind(member, group, fake_submit)
            tick(member)
            assert not member.last_error, member.last_error
            # 第一顺位 510300.SH(减 50 股零股) 被跳过后，继续提交了后续标的买单，且按笔预留了 fee_reserve
            assert attempts[0][0] == '510300.SH' and attempts[0][1] == {'test': 0}
            assert len(attempts) == 2 and attempts[1][0] != '510300.SH' and attempts[1][1]['test'] > 0
            group.close()
        # 模拟 WT 次日清空读取状态后重新获取因子，仍使用同一个策略对象与持仓账。
        overnight = strategy()
        loader = EtfLiveHistoryLoader(None, as_of=lambda: now, calendar=calendar_doc,
                                      factors=factors, factor_day=lambda: now.date())
        overnight.factor_check = loader.ensure_session
        tick(overnight)
        assert overnight.market_day == today
        journal_before = journal.read()
        snapshot = storage/'factors'/SNAPSHOT
        revision = json.loads(snapshot.read_bytes())
        code = wt_symbol('510500.SH')
        delayed = json.loads(snapshot.read_bytes())
        delayed['records'][code]['through'] = day_number(today)
        snapshot.write_text(json.dumps(delayed))
        received = {}

        def feed(code, dates, factors):
            received[code] = list(zip(dates, factors))

        now = datetime.combine(next_day, time(10, 0, 2), SH)
        assert loader.load_adj_factors(feeder=feed)
        assert received[code][-1][0] < day_number(next_day)
        ctx.factors = factors.document
        write_history(helper, WTSBarStruct, market, storage, instruments, first, next_day)
        overnight.on_session_begin(ctx, day_number(next_day))
        assert not overnight.ticks and overnight.market is None
        tick(overnight)
        assert overnight.market is None and '尚未同步' in overnight.last_error

        def reload_factors():
            assert loader.load_adj_factors(feeder=feed)
            ctx.factors = factors.document
            return True

        ctx.stra_reload_adjustment_factors = Mock(return_value=False)
        revision['records'][code]['events'].append([day_number(next_day), 2.])
        snapshot.write_text(json.dumps(revision))
        now += timedelta(minutes=1)
        tick(overnight)
        ctx.stra_reload_adjustment_factors.assert_called_once()
        assert overnight.market is None and '尚未重新加载' in overnight.last_error

        ctx.stra_reload_adjustment_factors.side_effect = reload_factors
        now += timedelta(minutes=1)
        tick(overnight)
        assert ctx.stra_reload_adjustment_factors.call_count == 2
        assert received[code][-1] == (day_number(next_day), 4.)
        assert overnight.market_day == next_day and not overnight.last_error
        assert ctx.positions == {code: 11100} and journal.read() == journal_before and len(ctx.sent) == 1
        print('PASS 八 ETF 在线 CTA：只读、实算目标、未结冻结、持仓、跨日因子更新和账户恢复')

if __name__ == '__main__':
    main()
