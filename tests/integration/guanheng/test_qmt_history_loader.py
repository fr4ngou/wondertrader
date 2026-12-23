"""核对本地日历覆盖晚于预热起点时的回测行为。"""
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def loader_module(monkeypatch):
    adapters = Path(__file__).resolve().parents[3]/'src/QmtAdapters'
    monkeypatch.syspath_prepend(str(adapters))
    from proxy.collection_archive import Bar
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(WTSBarStruct=Bar))
    monkeypatch.setitem(sys.modules, 'wtpy.ExtModuleDefs', SimpleNamespace(BaseExtDataLoader=object))
    # 单独载入，避免把仅测试使用的 wtpy 替身留在 history.wtpy_loader 中。
    spec = spec_from_file_location('history.test_loader', adapters/'history/wtpy_loader.py')
    module = module_from_spec(spec)
    spec.loader.exec_module(module)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    Clock.current = Clock(2026, 12, 18, 15, tzinfo=module.SHANGHAI)
    module.datetime = Clock
    return module


def test_fixed_loader_isolated_from_live_and_requires_explicit_bounds(loader_module):
    from history.bars import Bar, HistoryResult
    code = 'SSE.ETF.510300'
    source, feed = Mock(), Mock()
    start = loader_module.datetime(2024, 1, 2, tzinfo=loader_module.SHANGHAI)
    end = start + timedelta(days=7)
    cutoff = end - timedelta(hours=9)
    for bounds in (dict(start=start), dict(end=end), dict(start=end, end=start)):
        with pytest.raises((TypeError, ValueError)):
            loader_module.QmtHistoryLoader(source, as_of=cutoff, **bounds)
    loader = loader_module.QmtHistoryLoader(source, start=start, end=end, as_of=cutoff)
    assert not hasattr(loader, 'load_today_bars')
    source.query.assert_not_called()
    source.query.return_value = HistoryResult((Bar(start, 1, 2, 1, 2, 100, 200),), 'qmt', True)
    assert loader.load_raw_his_bars(code, 'd1', feed)
    source.query.assert_called_once_with(code, 'd1', start, end, as_of=cutoff, adjustment='none')
    rows, n = feed.call_args.args
    assert n == 1 and rows[0].date == 20240102 and rows[0].time == 0
    source.query.side_effect = OSError('interrupted')
    assert not loader.load_raw_his_bars(code, 'd1', feed)
    assert loader.failures[(code, 'd1')] == 'interrupted'
    feed.assert_called_once()


def test_main_bars_retries_missing_initial_window_once_per_minute(monkeypatch):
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
        return online_bars(cfg, ctx, code, period, count)

    # 即使时间标签不连续，历史可按实际行向前取，不受最近一天日历范围限制。
    previous = MainBars('SSE.ETF.510300', 'd1', 2, history)
    ctx.stra_get_bars.return_value = SimpleNamespace(closes=[1, 2], bartimes=[20261214, 20261216])
    assert previous.prepare(ctx)
    ctx.stra_get_bars.reset_mock()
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


def test_shared_market_root_overrides_private_online_settings(tmp_path):
    from strategies.host.drivers import QmtProxyDriver
    from strategies.market_data import market_config
    import json

    shared = tmp_path / 'shared'
    (shared / 'history/his').mkdir(parents=True)
    calendar = shared / 'calendar.json'
    calendar.write_text('{}')
    session = shared / 'sessions.json'
    session.write_text('{}')
    data = dict(collection_enabled=True, storage_root=str(shared),
                calendar_file=str(calendar), session_file=str(session))
    (tmp_path / 'market_data.json').write_text(json.dumps(data))
    private = dict(storage_root='wrong', calendar_file='bad', session_file='old')
    resolved = QmtProxyDriver._resolve_market_and_state_paths(
        tmp_path / 'online.local.json', dict(market_data_config='market_data.json', **private), tmp_path, tmp_path)
    assert resolved == (tmp_path, shared, calendar, session, True)
    manifest = dict(id='example', engine='cta', market_data=dict(
        online=dict(mode='wt_local', adjustment='none', **private)))
    assert market_config(manifest, 'online', shared=data, shared_calendar=True)['storage_root'] == shared


def test_shared_reader_uses_native_layout_even_with_legacy_template(tmp_path):
    from strategies.market_data import online_store

    template = dict(module='WtDataStorage', path='old', his_path='legacy/his', adjust_flag=3)
    store = online_store({'storage_root': tmp_path}, template)
    assert store == dict(module='WtDataStorage', path=str(tmp_path / 'history'), adjust_flag=3)


def test_reader_registration_and_close_deadline(tmp_path, monkeypatch):
    from strategies import market_data
    from guanheng_app.strategy_groups import readers_stopped
    import json
    import os

    clock = Mock(wraps=datetime)
    now = datetime(2026, 12, 21, 9, 0, tzinfo=market_data.SHANGHAI)
    clock.now.return_value = now
    monkeypatch.setattr(market_data, 'datetime', clock)
    work = tmp_path / 'work'
    with pytest.raises(ValueError, match='尚未核对'):
        market_data.ReaderSession(tmp_path, 'early', managed=True)
    (work / 'strategy-data-ready-20261221').touch()
    app = market_data.ReaderSession(tmp_path, 'web', managed=True)
    cli = market_data.ReaderSession(tmp_path, 'cli', managed=False, cli=True)
    market_data.ReaderSession(tmp_path, 'cli', managed=False, cli=True)
    registrations = [json.loads(p.read_bytes()) for p in (work / 'strategy-readers').glob('*.json')]
    assert len({r['reader_id'] for r in registrations if r['run_id'] == 'cli' and r['pid'] == os.getpid()}) == 2
    assert not app.closing() and not cli.closing()
    clock.now.return_value = now.replace(hour=15, minute=5)
    assert app.closing(starting=True) and not app.closing()
    (work / 'strategy-drain-request-20261221').touch()
    assert cli.closing()
    with pytest.raises(ValueError, match='暂停在线策略启动'):
        market_data.ReaderSession(tmp_path, 'late', managed=True)
    clock.now.return_value = now.replace(hour=15, minute=30)
    assert app.closing()
    clock.now.return_value = now + timedelta(days=1)
    assert app.closing() and cli.closing()
    assert not readers_stopped(work)
    monkeypatch.setattr('guanheng_app.strategy_groups.identity', lambda *args, **kwargs: None)
    assert readers_stopped(work)
    assert not list((work / 'strategy-readers').glob('*.json'))


@pytest.mark.parametrize('period,values', [
    ('m1', [202612170931, 202612171000]),
    ('d1', [20261216, 20261217]),
])
def test_native_cta_replay_checks_declared_dsb_before_running(tmp_path, period, values):
    from strategies.market_data import _check_replay_bars

    import numpy as np

    def bars(labels):
        data = np.zeros(len(labels), dtype=[('date', 'u4'), ('time', 'u8')])
        if period == 'd1':
            data['date'] = labels
        else:
            data['time'] = [v - 199000000000 for v in labels]
        return SimpleNamespace(ndarray=data)

    path = tmp_path / '510300.dsb'
    helper = Mock()
    with pytest.raises(ValueError, match='缺少本地'):
        _check_replay_bars(helper, path, period, 20261217, 20261217)
    path.touch()
    for labels, error in ((values * 2, '乱序'), (values[::-1], '乱序'), ([], '无法读取')):
        helper.read_dsb_bars.return_value = bars(labels)
        with pytest.raises(ValueError, match=error):
            _check_replay_bars(helper, path, period, 20261217, 20261217)
    helper.read_dsb_bars.return_value = bars(values)
    _check_replay_bars(helper, path, period, 20261217, 20261217)
    with pytest.raises(ValueError, match='未覆盖'):
        _check_replay_bars(helper, path, period, 20261218, 20261218)


def test_cta_sparse_replay_only_rejects_verified_missing_days(tmp_path, caplog):
    import json
    from hashlib import sha256
    import numpy as np
    from strategies.market_data import _check_replay_bars

    path = tmp_path / 'his/day/SSE/510300.dsb'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'sparse')
    helper = Mock()
    days = [20261214, 20261215, 20261216, 20261217]
    helper.read_dsb_bars.return_value = SimpleNamespace(ndarray=np.array(
        [(20261215,), (20261217,)], dtype=[('date', 'u4')]))

    def check():
        _check_replay_bars(helper, path, 'd1', days[0], days[-1], days=days)

    check()
    assert '20261214' in caplog.text
    evidence = tmp_path / '.coverage/his/day/SSE/510300.json'
    evidence.parent.mkdir(parents=True)
    evidence.write_text(json.dumps(dict(days=days, sha256='stale')))
    check()
    digest = sha256(path.read_bytes()).hexdigest()
    evidence.write_text(json.dumps(dict(days=days[1:], sha256=digest)))
    with pytest.raises(ValueError, match='20261216'):
        check()
