"""合成八 ETF 行情和券商账户，验证在线 CTA 实际模型、目标提交及恢复。"""
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json

from eight_etf_cta import ROOT, CODES, Market, calendar, pb, SH
sys.path.insert(0, str(ROOT/'strategies/strategy_v1_wtpy'))
from launch_settings import effective_settings
from online import Online, check_recovery, wt_symbol, SYMBOLS
from run import Journal
from history.bars import HistorySource

now = datetime(2024, 9, 10, 10, 0, 2, tzinfo=SH)


class Context:
    def __init__(self):
        self.sent = []
        self.positions = {}

    def stra_get_date(self):
        return int(now.strftime('%Y%m%d'))

    def stra_get_time(self):
        return int((now+timedelta(minutes=1)).strftime('%H%M'))

    def stra_get_bars(self, *args):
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

    def trading_days(self, first, end):
        return tuple(calendar(first, end - timedelta(days=1)))

    def snapshot(self, day):
        stamp = int(now.timestamp()*1000)
        return dict(positions=self.positions, cash=Decimal('900000'), assets=Decimal('1000000'),
                    working=self.working, oldest_ms=stamp, newest_ms=stamp, fills=self.fills)


def main():
    global now
    source = Market()
    stub = SimpleNamespace(QueryBars=lambda request, timeout: source.QueryBars(request, None))
    history = HistorySource(SimpleNamespace(history=stub,timeout=3))
    account, ctx = Account(), Context()
    with TemporaryDirectory() as tmp, sqlite3.connect(':memory:') as db:
        folder = Path(tmp)
        journal = Journal(db)
        settings = effective_settings()
        settings['parameters']['capital'] = 500000
        def strategy():
            return Online(settings['parameters'], account, history, journal, clock=lambda: now)
        def tick(strat):
            for sym in SYMBOLS:
                strat.on_tick(ctx, wt_symbol(sym), dict(price=9 if sym=='510500.SH' else 10,
                    action_date=ctx.stra_get_date(),action_time=int(now.strftime('%H%M%S'))*1000))
        st = strategy()
        check_recovery(folder, journal.read(), account.snapshot(0))
        tick(st)
        st.calculate(ctx)
        assert source.queries == {(s, a) for s in CODES for a in (pb.ADJUSTMENT_RAW, pb.ADJUSTMENT_FORWARD_RATIO)}
        assert not ctx.sent and not journal.read()
        now += timedelta(minutes=1)
        st.execution_enabled = True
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
