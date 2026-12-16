"""核对本地日历覆盖晚于预热起点时的回测行为。"""
from datetime import date, datetime, time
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


def test_etf_raw_daily_reads_wt_dsb_and_reports_a_missing_date(tmp_path, monkeypatch):
    project = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(project/'src/QmtAdapters'))
    monkeypatch.syspath_prepend(str(project/'strategies/strategy_v1_wtpy'))
    bars = Mock()
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(WTSBarStruct=object))
    monkeypatch.setitem(sys.modules, 'wtpy.ExtModuleDefs', SimpleNamespace(BaseExtDataLoader=object))
    monkeypatch.setitem(sys.modules, 'wtpy.wrapper', SimpleNamespace(WtDataHelper=lambda: bars))
    from native_history import FactorHistoryLoader, RawDaily, SHANGHAI

    previous, current = date(2024, 9, 9), date(2024, 9, 10)
    archive = tmp_path/'his/day/SSE/510300.dsb'
    archive.parent.mkdir(parents=True)
    archive.touch()
    reader = RawDaily(tmp_path, lambda first, last: [day for day in (previous, current) if first <= day <= last])
    row = {'date': 20240909, 'open': 1, 'high': 2, 'low': 1, 'close': 2, 'volume': 100, 'turnover': 180}
    bars.read_dsb_bars.return_value = SimpleNamespace(ndarray=[row])
    start = datetime.combine(previous, time.min, SHANGHAI)
    end = datetime(2024, 9, 10, 16, tzinfo=SHANGHAI)
    result = reader.query('SSE.ETF.510300', 'd1', start, end, as_of=end.replace(hour=14))
    assert result.complete and result.source == 'wt' and result.bars[0].close == 2
    assert bars.read_dsb_bars.call_args.args == (str(archive),)
    loader = FactorHistoryLoader(reader, start, end, as_of=end, document={})
    feed = Mock()
    assert not loader.load_raw_his_bars('SSE.ETF.510300', 'm5', feed)
    assert not loader.load_raw_his_bars('SSE.ETF.510300', 'd1', feed)
    assert 'WT 本地 DSB 缺少' in loader.failures['SSE.ETF.510300', 'd1']
    feed.assert_not_called()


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
    shared = eight_etf_host.stage_online_market(tmp_path, manifest['instruments'])
    config = market_config(manifest, 'online', {}, json.loads(shared.read_bytes()))
    storage = config['storage_root']
    proof = json.loads((storage/'factors'/PROOF).read_bytes())
    assert proof['porters'] == dict(online='live', backtest='backtest')
    assert engine.store_bars.call_count == len(manifest['instruments'])
