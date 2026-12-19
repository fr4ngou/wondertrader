"""核对本地日历覆盖晚于预热起点时的回测行为。"""
from contextlib import ExitStack
from datetime import date, datetime
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_replay_keeps_requested_dates_and_only_shortens_warmup():
    spec = spec_from_file_location('etf_runbt', Path(__file__).resolve().parents[3]
                                   / 'strategies/strategy_v1_wtpy/runBT.py')
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    floor = date(2024, 1, 1)
    start, end = date(2024, 9, 9), date(2024, 9, 13)
    def calendar(first, last):
        assert last == end
        assert first >= floor
        return [day for day in (floor, start, end) if day >= first]
    assert module.replay_calendar(calendar, floor, start, end) == (floor, [floor, start, end])
    with pytest.raises(ValueError, match='未覆盖回测起始日'):
        module.replay_calendar(calendar, floor, date(2023, 12, 29), end)


def test_live_loader_clips_only_the_request_to_the_source_calendar(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]/'src/QmtAdapters'))
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(WTSBarStruct=object))
    monkeypatch.setitem(sys.modules, 'wtpy.ExtModuleDefs', SimpleNamespace(BaseExtDataLoader=object))
    from history.wtpy_loader import QmtHistoryLoader, SHANGHAI

    source = Mock()
    source.query.return_value = SimpleNamespace(complete=True, bars=())
    start = datetime(2026, 12, 11, tzinfo=SHANGHAI)
    end = datetime(2026, 12, 19, tzinfo=SHANGHAI)
    calendar = dict(calendar_coverage=dict(SH=[20261214, 20261217], SZ=[20261211, 20261218]))
    loader = QmtHistoryLoader(source, as_of=end, calendar=calendar)
    feed = Mock(spec=lambda *_: None)
    assert not loader.load_bars_by_range('SSE.ETF.510300-', 'd1', start, end, feed)
    source.query.assert_called_once_with('SSE.ETF.510300', 'd1', start.replace(day=14), end.replace(day=18),
                                         as_of=end, adjustment='none')
    source.query.reset_mock()
    assert not loader.load_bars_by_range('SSE.ETF.510300', 'd1', start, start.replace(day=14), feed)
    assert not loader.load_bars_by_range('OTHER.ETF.510300', 'd1', start, end, feed)
    source.query.assert_not_called()
    assert not loader.load_bars_by_range('SZSE.ETF.159780', 'd1', start, end, feed)
    source.query.assert_called_once_with('SZSE.ETF.159780', 'd1', start, end, as_of=end, adjustment='none')
    feed.assert_not_called()


def test_backtest_range_can_return_confirmed_suspensions_without_bars(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]/'src/QmtAdapters'))
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(WTSBarStruct=object))
    monkeypatch.setitem(sys.modules, 'wtpy.ExtModuleDefs', SimpleNamespace(BaseExtDataLoader=object))
    from history.wtpy_loader import QmtHistoryLoader, SHANGHAI

    start = datetime(2026, 12, 14, tzinfo=SHANGHAI)
    end = datetime(2026, 12, 20, tzinfo=SHANGHAI)
    calendar = dict(calendar_coverage=dict(SH=[20261214, 20261219], SZ=[20261214, 20261219]),
                    calendar_weekday_closures=dict(SH=[20261216], SZ=[20261216]))
    source = Mock()
    source.query.return_value = SimpleNamespace(complete=True, bars=())
    source.query_daily_suspensions.return_value = {
        20261214: True, 20261215: False, 20261216: True, 20261217: True}
    feed = Mock()
    loader = QmtHistoryLoader(source, as_of=end, calendar=calendar)
    assert loader.load_bars_by_range('SSE.ETF.510300', 'd1', start, end, feed)
    source.query_daily_suspensions.assert_called_once_with('SSE.ETF.510300', 20261214, 20261218)
    feed.suspended_days.assert_called_once_with([20261214, 20261217])
    feed.assert_not_called()


def test_backtest_qmt_source_is_opened_lazily_and_reused(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]/'src/QmtAdapters'))
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(WTSBarStruct=object))
    monkeypatch.setitem(sys.modules, 'wtpy.ExtModuleDefs', SimpleNamespace(BaseExtDataLoader=object))
    from strategies.market_data import register_backtest_history
    import history.bars

    client = Mock()
    create = Mock(return_value=client)
    source_type = Mock()
    monkeypatch.setitem(sys.modules, 'sdk.python_client', SimpleNamespace(Client=create))
    monkeypatch.setattr(history.bars, 'HistorySource', source_type)
    monkeypatch.setenv('GUANHENG_BACKTEST_QMT_CONFIG', str(tmp_path/'client.json'))
    monkeypatch.setenv('GUANHENG_BACKTEST_QMT_STUBS', str(tmp_path))
    calendar = dict(calendar_coverage=dict(SH=[20261214, 20261219], SZ=[20261214, 20261219]))
    engine = Mock()
    with ExitStack() as stack:
        register_backtest_history(engine, calendar, None, stack)
        loader, = engine.set_extended_data_loader.call_args.args
        create.assert_not_called()
        loader.source.query('history')
        loader.source.query_daily_suspensions('suspensions')
        create.assert_called_once_with(str(tmp_path/'client.json'))
        source_type.assert_called_once_with(client)
        source_type.return_value.query.assert_called_once_with('history')
        source_type.return_value.query_daily_suspensions.assert_called_once_with('suspensions')
    client.close.assert_called_once()


def test_etf_backtest_acceptance_fixture_uses_local_inputs(tmp_path, monkeypatch):
    project = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(project/'tests/integration/qmt_cpp_adapters'))
    module = spec_from_file_location('etf_acceptance', project/'tests/integration/qmt_cpp_adapters/eight_etf_cta.py')
    fixture = module_from_spec(module)
    module.loader.exec_module(fixture)
    from history.factors import PROOF
    from proxy.collection_archive import Bar
    from proxy.exchange_calendar import load_calendar

    instruments = ['SSE.ETF.510300', 'SZSE.ETF.159780']
    first, last = date(2024, 1, 1), fixture.END
    porters = dict(online='mock-online', backtest='mock-backtest')
    config, storage = fixture.write_market_config(tmp_path, first, last, instruments, porters)
    paths = json.loads(config.read_bytes())
    assert paths['storage_root'] == str(storage)
    assert load_calendar(paths['calendar_file'])['calendar_weekday_closures']['SH'] == [20240101]
    assert json.loads((storage/'factors'/PROOF).read_bytes())['porters'] == porters
    helper, market = Mock(), fixture.Market()
    fixture.write_history(helper, Bar, market, storage, instruments, first, last)
    args = [call.args for call in helper.store_bars.call_args_list]
    assert [Path(path).relative_to(storage).as_posix() for path, *_ in args] == [
        'history/his/day/SSE/510300.dsb', 'history/his/day/SZSE/159780.dsb']
    assert all(bars[0].date == 20240102 and bars[-1].date == 20240913 and count == len(bars) and period == 'd'
               for _, bars, count, period in args)
    market.omit = date(2024, 9, 2)
    helper.reset_mock()
    fixture.write_history(helper, Bar, market, storage, instruments[:1], first, last)
    assert 20240902 not in [bar.date for bar in helper.store_bars.call_args.args[1]]


def test_etf_online_acceptance_prepares_local_market_before_launch(tmp_path, monkeypatch):
    project = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(project/'tests/integration/qmt_cpp_adapters'))
    import eight_etf_host
    from history.factors import PROOF
    from proxy.collection_archive import Bar
    from strategies.market_data import market_config

    engine = Mock()
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(__file__='mock-wtpy', WTSBarStruct=Bar))
    monkeypatch.setitem(sys.modules, 'wtpy.wrapper', SimpleNamespace(WtDataHelper=lambda: engine))
    monkeypatch.setitem(sys.modules, 'wtpy_native_history', SimpleNamespace(porters=lambda mode, _: {'sha256': mode}))
    manifest = json.loads((project/'strategies/strategy_v1_wtpy/strategy.json').read_bytes())
    shared = eight_etf_host.stage_online_market(tmp_path, manifest['instruments'], 1)
    config = market_config(manifest, 'online', {}, json.loads(shared.read_bytes()))
    storage = config['storage_root']
    proof = json.loads((storage/'factors'/PROOF).read_bytes())
    assert proof['porters'] == dict(online='live', backtest='backtest')
    assert engine.store_bars.call_count == len(manifest['instruments'])


def test_main_bars_retries_missing_initial_window_only_once_per_minute(monkeypatch):
    from strategies import market_data
    from strategies.market_data import MainBars, online_bars, SHANGHAI

    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 18, 10, 30, 20, tzinfo=SHANGHAI)
    monkeypatch.setattr(market_data, 'datetime', clock)

    ctx = Mock()
    ctx.stra_get_date.return_value = 20261218
    ctx.stra_get_time.return_value = 1030
    cfg = dict(calendar=dict(version='fixture', calendar_coverage={k: [20261217, 20261218] for k in ('SH', 'SZ')},
                             calendar_weekday_closures=dict(SH=[], SZ=[])))

    def history(ctx, code, period, count):
        return online_bars(cfg, ctx, code, period, count, 1)

    # 即使本地能读到更老的日线，预热窗口内不足 2 根时也不能提前标记 ready。
    short = MainBars('SSE.ETF.510300', 'd1', 2, history)
    assert not short.prepare(ctx)
    ctx.stra_get_bars.assert_not_called()
    ctx.stra_get_bars.side_effect = [None, SimpleNamespace(closes=[1, 2], bartimes=[202612181025, 202612181030])]
    main = MainBars('SSE.ETF.510300', 'm5', 2, history)
    assert not main.prepare(ctx)
    ctx.stra_get_time.return_value = 1031
    assert not main.prepare(ctx)
    ctx.stra_get_bars.assert_called_once_with('SSE.ETF.510300', 'm5', 2, isMain=True)
    clock.now.return_value = clock.now.return_value.replace(minute=31)
    assert main.prepare(ctx)
    ctx.stra_get_time.return_value = 1032
    assert main.prepare(ctx) and ctx.stra_get_bars.call_count == 2

    # WT 在 10:31 的 Tick 回调里报告 10:32，Reader 最晚只能读到 10:31。
    ctx.stra_get_bars.side_effect = [SimpleNamespace(closes=[1, 2], bartimes=[202612181030, 202612181031])]
    assert MainBars('SSE.ETF.510300', 'm1', 2, history).prepare(ctx)
