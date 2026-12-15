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
from native_history import FactorHistoryLoader, FactorInput, RawDaily, factor_archive, saved_calendar
from online import Online, wt_symbol, SYMBOLS
from online_guard import ExecutionGuard, check_recovery
from run import Journal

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

    def read_dsb_bars(self, path):
        return SimpleNamespace(ndarray=self.series[path])


class Context:
    def __init__(self, loader):
        self.loader = loader
        self.sent = []
        self.positions = {}
        self.requests = set()

    def stra_get_date(self):
        return int(now.strftime('%Y%m%d'))

    def stra_get_time(self):
        return int((now+timedelta(minutes=1)).strftime('%H%M'))

    def stra_get_fund_data(self, flag):
        assert flag == 0
        return 0

    def stra_get_bars(self, code, period, count):
        assert period == 'd1'
        self.requests.add(code)
        rows = []
        if self.loader.load_final_his_bars(code, period, lambda bars, _size: rows.extend(as_rows(bars))):
            return SimpleNamespace(ndarray=rows[-count:])
        return None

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
    with TemporaryDirectory() as tmp, sqlite3.connect(':memory:') as db, patch('wtpy.wrapper.WtDataHelper', lambda: helper):
        folder = Path(tmp)
        journal = Journal(db)
        settings = effective_settings()
        settings['parameters']['capital'] = 500000
        instruments = settings['instruments']
        today = now.date()
        first = today - timedelta(days=365)
        shared, storage = write_market_config(folder, first, today, instruments, dict(online='mock', backtest='mock'))
        calendar, _ = saved_calendar(json.loads(shared.read_bytes())['calendar_file'])
        archive = RawDaily(storage/'history', calendar)
        factors = FactorInput(factor_archive(storage), instruments, int(today.strftime('%Y%m%d')))
        loader = FactorHistoryLoader(archive, datetime.combine(first, time.min, SH),
                                     datetime.combine(today + timedelta(days=1), time.min, SH),
                                     as_of=lambda: now, document=factors.document)
        ctx = Context(loader)

        def strategy():
            return Online(settings['parameters'], ExecutionGuard(account, calendar=calendar), journal, clock=lambda: now)
        def tick(strat):
            for sym in SYMBOLS:
                strat.on_tick(ctx, wt_symbol(sym), dict(price=9 if sym=='510500.SH' else 10,
                    action_date=ctx.stra_get_date(),action_time=int(now.strftime('%H%M%S'))*1000))
        market.omit = today - timedelta(days=1)
        write_history(helper, WTSBarStruct, market, storage, instruments, first, today)
        missing = strategy()
        tick(missing)
        assert '缺少' in missing.last_error and not ctx.sent
        assert any('已闭合的完整日线窗口' in reason for reason in loader.failures.values())
        market.omit = None
        write_history(helper, WTSBarStruct, market, storage, instruments, first, today)
        st = strategy()
        check_recovery(folder, journal.read(), account.snapshot(0))
        tick(st)
        st.calculate(ctx)
        assert ctx.requests == {code + suffix for code in instruments for suffix in ('', '-')}
        assert not loader.failures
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
        print('PASS 八 ETF 在线 CTA：只读、实算目标、未结冻结、券商成交、持仓和重启')

if __name__ == '__main__':
    main()
