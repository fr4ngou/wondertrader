"""隔离临时正式 DSB 与联合账本回归。"""
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from wtpy_bt_range_history import ROOT, CODE, AUX_CODE, bars, stamp
from strategies.host.joint_execution import Portfolio


def settings():
    return dict(strategy='first', members=[dict(instance_name='second')], initial_capital=3500, weights={'first': 1, 'second': 1}, explicit_weights=True,
                fees=dict(commission_bps=1, minimum_fee=1, sell_tax_bps=5),
                slippage=dict(unit='ticks', value=1))


@pytest.mark.parametrize('buy,expected', [(100, 100), (50, 0), (285, 300)])
def test_round_lot_netting(buy, expected):
    config = settings()
    config['members'].append(dict(instance_name='seller'))
    config['weights']['seller'] = 1
    account = Portfolio(config, {CODE: dict(minlots=100, pricetick=0.001)})
    account.decide(202401091000, {('seller', CODE): 100})
    account.match(202401091001, {CODE: 1})
    account.decide(202401101000, {('first', CODE): buy, ('second', CODE): buy, ('seller', CODE): 0})
    account.match(202401101001, {CODE: 10})
    account.mark(202401101001, {CODE: 10.0005})
    assert account.marks[CODE] == 10001
    account.mark(202401101002, {CODE: 0})
    assert account.marks[CODE] == 10001
    report = account.report()
    assert sum(row['filled'] for row in report['trades'][1:]) == expected
    assert all(sum(row['allocations'].values()) == row['filled'] for row in report['trades'])
    assert report['conflict_qty'] == 200
    assert report['unexecuted_qty'] + expected == 2 * buy + 100
    if buy == 285:
        assert {entry['reason'] for member in report['members'].values()
                for entry in member['exceptions']} == {'conflict', 'cash', 'lot_size'}


def test_weights_and_shadow_advance():
    for invalid in ({'first': 1}, {'first': 0, 'second': 1}, {'first': float('inf'), 'second': 1}):
        with pytest.raises(ValueError):
            Portfolio(dict(settings(), weights=invalid), {})
    account = Portfolio(settings(), {CODE: dict(minlots=100, pricetick=0.001)})
    book = account.books['first']
    book.cash = book.initial = 0
    account.decide(202401091000, {('first', CODE): 100})
    account.match(202401091001, {CODE: 10})
    account.mark(202401091001, {CODE: 10})
    assert book.initial > 0 and book.cash == 0
    assert account.report()['cash_delta'] == -book.initial


@pytest.mark.skipif(not find_spec('wtpy'), reason='需要 WT 上下文')
@pytest.mark.parametrize('advance', [False, True])
def test_member_fund_flags_exclude_initial_and_advance(advance):
    from types import SimpleNamespace
    from strategies.host.joint_backtest import MemberBacktestContext

    portfolio = Portfolio(dict(settings(), slippage=dict(unit='ticks', value=0)),
                          {CODE: dict(minlots=100, pricetick=.001)})
    member = MemberBacktestContext(SimpleNamespace(portfolio=portfolio), dict(strategy='first', instruments=[CODE]))
    if advance:
        member.book.initial = member.book.cash = 0
    assert member.get_fund_data() == 0
    portfolio.decide(202401091000, {('first', CODE): 100})
    portfolio.match(202401091001, {CODE: 10})
    portfolio.mark(202401091001, {CODE: 11})
    if advance:
        assert member.book.initial == 1001000
    assert [member.stra_get_fund_data(i) for i in range(4)] == [99, 1, 99, 1]
    portfolio.decide(202401101000, {('first', CODE): 0})
    portfolio.match(202401101001, {CODE: 12})
    assert [member.get_fund_data(i) for i in range(4)] == [198, 200, 0, 2]
    for invalid in (-1, 4, True, 1.0, '1', None):
        assert member.stra_get_fund_data(invalid) == 0.0


def test_replaced_target_after_invalid_open():
    account = Portfolio(settings(), {CODE: dict(minlots=100, pricetick=0.001)})
    account.decide(202401091000, {('first', CODE): 100})
    account.match(202401091001, {CODE: 0})
    account.decide(202401091001, {('first', CODE): 0})
    account.match(202401091002, {CODE: 10})
    result = account.report()
    assert result['trades'] == [] and result['unexecuted_qty'] == 100
    assert result['members']['first']['exceptions'][0]['reason'] == 'superseded'


def test_split_conflict_and_reconciliation():
    account = Portfolio(settings(), {CODE: dict(minlots=100, pricetick=0.001)})
    first, second = ('first', CODE), ('second', CODE)
    account.decide(202401091000, {first: 300, second: 300})
    account.match(202401091000, {CODE: 1})
    assert not account.trades
    account.match(202401091001, {CODE: 10})
    assert account.trades[0]['allocations'] == {'first': 200, 'second': 100}
    assert account.trades[0]['price'] == 10001
    account.decide(202401101000, {first: 0, second: 200})
    account.match(202401101001, {CODE: 12})
    account.mark(202401101001, {CODE: 13})
    result = account.report()
    assert result['conflict_qty'] == 200 and result['unexecuted_qty'] == 500
    assert result['trades'][-1]['side'] == 2 and result['trades'][-1]['filled'] == 100
    assert all(sum(trade['allocations'].values()) == trade['filled'] for trade in result['trades'])
    assert result['equity'] == result['initial'] + sum(item['pnl'] for item in result['members'].values())
    assert result['cash'] == result['initial'] + result['cash_delta']
    assert result['fees'] == 2000


@pytest.mark.skipif(not find_spec('wtpy'), reason='需要 WT 原生 wheel')
def test_joint_native(tmp_path, monkeypatch):
    from wtpy import WTSBarStruct
    from wtpy.wrapper import WtDataHelper
    monkeypatch.chdir(tmp_path)
    folder = tmp_path/'history/his/min1/SSE'
    folder.mkdir(parents=True)
    values = bars(WTSBarStruct, [(stamp(202401090930 + index), 9 + index) for index in range(1, 12)], 'm1')
    dsb = folder/'510300.dsb'
    assert WtDataHelper().store_bars(str(dsb), values, len(values), 'm1')
    calendar = tmp_path/'calendar.json'
    calendar.write_text(json.dumps(dict(version='fixture', calendar_coverage=dict(SH=[20240109]*2, SZ=[20240109]*2),
                                        calendar_weekday_closures=dict(SH=[], SZ=[]))))
    config = tmp_path/'market.json'
    config.write_text(json.dumps(dict(storage_root=str(tmp_path), calendar_file=str(calendar))))
    root = ROOT/'strategies'
    spec = json.loads((root/'wtpy_demos/cta_signal_lab/strategy.json').read_bytes())
    key = spec['id']
    fingerprint = sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    member = dict(strategy=key, strategy_version=spec.get('version', 'v1'), instruments=[CODE],
                  parameters=dict(rule='ma', period='m1', days=2, barCnt=3))
    snapshot = dict(settings() | member, members=[dict(member, instance_name='second')],
                    period='m1', start='2024-01-09', end='2024-01-09', manifests={key: fingerprint})
    snapshot['weights'] = {key: 1, 'second': 1}
    request = tmp_path/'settings.json'
    request.write_text(json.dumps(snapshot))
    command = [sys.executable, '-B', '-m', 'strategies.host.joint_backtest', '--settings', str(request),
               '--market-data-config', str(config), '--strategy-root', str(root)]
    wheel = Path(find_spec('wtpy').origin).parents[1]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (ROOT, wheel))),
               GUANHENG_BACKTEST_ARCHIVE_ROOT=str(tmp_path))
    subprocess.run(command, env=env, check=True, timeout=45)
    output = next((tmp_path/'joint_cta').glob('*/portfolio.json'))
    result = json.loads(output.read_bytes())
    from guanheng_app import wtpy_native_results as archive
    run = archive.identity(tmp_path, output.parent)
    _, detail, _ = archive.read(tmp_path, output.parent, run, lambda: None, limit=50)
    assert detail['portfolio'] == result
    assert float(detail['points'][-1][1]) == result['equity'] / 1000
    assert result['snapshot'] == snapshot
    for item in result['members'].values():
        assert item['signals'][0]['time'] < item['trades'][0]['time']
    assert result['trades'][0]['filled'] == 200
    aux = folder/'510050.dsb'
    assert WtDataHelper().store_bars(str(aux), values, len(values), 'm1')
    partial = bars(WTSBarStruct, [(stamp(202401090930 + index), 9 + index)
                                 for index in range(1, 12) if index not in (4, 5, 6, 7)], 'm1')
    dsb.unlink()
    assert WtDataHelper().store_bars(str(dsb), partial, len(partial), 'm1')
    snapshot['members'][0]['instruments'] = [AUX_CODE]
    request.write_text(json.dumps(snapshot))
    subprocess.run(command, env=env, check=True, timeout=45)
    other = next(path for path in (tmp_path/'joint_cta').glob('*/portfolio.json') if path != output)
    members = json.loads(other.read_bytes())['members']
    gap = {202401090934, 202401090935, 202401090936, 202401090937}
    assert members[key]['trades'][0]['time'] == 202401090938
    assert members['second']['trades'][0]['time'] == 202401090934
    assert gap.isdisjoint(row['time'] for row in members[key]['signals'])
    assert gap <= {row['time'] for row in members['second']['signals']}
    aux.unlink()
    staggered = bars(WTSBarStruct, [(stamp(202401090930 + index), 9 + index)
                                    for index in range(1, 12) if index != 9], 'm1')
    assert WtDataHelper().store_bars(str(aux), staggered, len(staggered), 'm1')
    blocked = subprocess.run(command, env=env, capture_output=True, timeout=45)
    assert blocked.returncode and '交错缺线'.encode() in blocked.stderr
    dsb.unlink()
    failure = subprocess.run(command, env=env, capture_output=True, timeout=45)
    assert failure.returncode and '缺少本地回测 K 线'.encode() in failure.stderr


@pytest.mark.skipif(not find_spec('wtpy') or not find_spec('fastapi'), reason='需要 WT 与观衡运行环境')
def test_daily_job_publication(tmp_path, monkeypatch):
    from time import monotonic, sleep
    from types import SimpleNamespace
    from uuid import uuid4
    from wtpy import WTSBarStruct
    from wtpy.wrapper import WtDataHelper
    from guanheng_app.backtest_jobs import BacktestJobs, BacktestRequest
    from guanheng_app.job_publication import atomic, read, visible
    from guanheng_app.strategy_groups import Groups

    monkeypatch.chdir(tmp_path)
    folder = tmp_path/'history/his/day/SSE'
    folder.mkdir(parents=True)
    days = [20240108, 20240109, 20240110, 20240111, 20240112]
    values = bars(WTSBarStruct, [(stamp(day * 10000 + 1500), 10 + index) for index, day in enumerate(days)], 'd1')
    assert WtDataHelper().store_bars(str(folder/'510300.dsb'), values, len(values), 'd')
    calendar = tmp_path/'calendar.json'
    atomic(calendar, dict(version='fixture', calendar_coverage=dict.fromkeys(('SH', 'SZ'), [days[0], days[-1]]),
                          calendar_weekday_closures=dict(SH=[], SZ=[])))
    config = tmp_path/'market.json'
    atomic(config, dict(storage_root=str(tmp_path), calendar_file=str(calendar)))
    jobs = BacktestJobs(SimpleNamespace(strategy_root=ROOT/'strategies', backtest_archive_root=tmp_path/'reports',
                                        market_data_config=config, backtest_python=sys.executable))
    jobs.groups = Groups(SimpleNamespace(strategy_root=jobs.strategy_root, admission=jobs.admission))
    strategy = 'etf_signal_lab'
    jobs.groups.path.parent.mkdir(parents=True)
    atomic(jobs.groups.path, dict(daily=dict(strategy_id=strategy, strategy_version='v1', revision='one', uid='abc',
           definition=dict(name='daily', strategy=strategy, members=[dict(name='second', parameters=dict(days=2))]))))
    key = uuid4()
    jobs.start(key, BacktestRequest(group_id='daily', start='2024-01-08', end='2024-01-12',
                                    parameters=dict(days=2), initial_capital=5000))
    atomic(jobs.groups.path, {})
    directory = jobs.directory(key)
    deadline = monotonic() + 45
    while monotonic() < deadline:
        status = jobs.status(key)
        if status['state'] in ('completed', 'failed'):
            break
        sleep(.1)
    assert status['state'] == 'completed', (status, (directory/'run.log').read_bytes()[-900:])
    output = jobs.root/read(directory/'finished.json')['relative']
    assert visible(jobs.root, output)
    result = read(output/'portfolio.json')
    assert result['snapshot'] == status['snapshot']
    assert result['trades'][0]['time'] == 202401111500
    assert result['trades'][0]['allocations'] == {strategy: 100, 'second': 100}
    (output/'portfolio.json').unlink()
    assert not visible(jobs.root, output)


def test_full_position_rotation_and_bad_close():
    cfg = dict(settings(), initial_capital=205, slippage=dict(unit='ticks', value=0))
    cfg['fees']['minimum_fee'] = 5
    buy, sell = sorted((CODE, AUX_CODE))
    portfolio = Portfolio(cfg, dict.fromkeys((buy, sell), dict(minlots=100, pricetick=0.001)))
    portfolio.decide(202401091000, {('first', sell): 200})
    portfolio.match(202401091001, {sell: 1})
    portfolio.mark(202401091001, {sell: 0})
    assert portfolio.ledger.cash == 0 and portfolio.marks[sell] == 1000
    portfolio.decide(202401101000, {('first', sell): 0, ('second', buy): 100})
    portfolio.match(202401101001, {sell: 1, buy: 1})
    assert [(trade['code'], trade['filled']) for trade in portfolio.trades] == [(sell, 200), (sell, 200), (buy, 100)]
    assert portfolio.ledger.cash == 90000 and portfolio.report()['unexecuted_qty'] == 0


@pytest.mark.parametrize('t0', [False, True])
def test_same_day_netting(t0):
    portfolio = Portfolio(dict(settings(), t0_etfs=[CODE] if t0 else []), {CODE: dict(minlots=100, pricetick=.001)})
    portfolio.decide(202401091000, {('first', CODE): 200})
    portfolio.match(202401091001, {CODE: 1})
    portfolio.decide(202401091002, {('first', CODE): 0, ('second', CODE): 100})
    portfolio.match(202401091003, {CODE: 1})
    report = portfolio.report()
    assert report['conflict_qty'] == (200 if t0 else 0)
    assert report['trades'][-1]['allocations'] == ({'first': 100} if t0 else {'second': 100})
    error, = report['members']['first']['exceptions']
    assert (error['reason'], error['quantity']) == (('conflict', 100) if t0 else ('not_sellable', 200))


def test_member_contract_and_warmup():
    from types import SimpleNamespace
    from unittest.mock import Mock
    import numpy as np
    from strategies.host.joint_backtest import JointClock, MemberBacktestContext
    portfolio = Portfolio(dict(settings(), start='2024-01-09', end='2024-01-09'),
                          {CODE: dict(minlots=100, pricetick=.001)})
    clock = SimpleNamespace(portfolio=portfolio, stamp=202401091000, targets={}, period='m1',
                            codes=[CODE, AUX_CODE], context=Mock())
    JointClock.select_clock(clock, {CODE: np.array([202401081000, 202401091001]),
                                    AUX_CODE: np.array([202401091001, 202401091002])})
    assert clock.main == AUX_CODE
    member = MemberBacktestContext(clock, dict(strategy='first', instruments=[CODE]))
    member.get_bars(CODE, 'm5', 3)
    clock.context.stra_get_bars.assert_called_once_with(CODE, 'm5', 3, isMain=False)
    member.prepare_bars(CODE, 'd1', 2)
    clock.context.stra_prepare_bars.assert_called_once_with(CODE, 'd1', 2, isMain=False)
    member.enter_long(CODE, 200)
    member.stra_enter_long(CODE, 100)
    member.exit_long(CODE, 100)
    assert clock.targets == {('first', CODE): 200}
    portfolio.decide(clock.stamp, clock.targets)
    clock.stamp += 1
    portfolio.match(clock.stamp, {CODE: 1})
    assert member.get_position(CODE, bonlyvalid=True) == 0
    assert member.get_all_position() == {CODE: 200}
    assert member.get_first_entertime(CODE) == clock.stamp
    assert member.get_last_enterprice(CODE) == 1.001
    assert member.get_position_avgpx(CODE) == pytest.approx(1.006)
    assert member.get_position_profit(CODE) == -1 and member.get_fund_data(3) == 1
    assert member.get_date() == 20240109 and member.get_time() == 1001
