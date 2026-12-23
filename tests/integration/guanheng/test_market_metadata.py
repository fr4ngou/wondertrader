import json
from datetime import date, datetime, time, timedelta
from time import monotonic
from types import SimpleNamespace

import pytest

from guanheng_app.qmt_market import QmtMarket, SH, market_metadata, midnight, protocol_directory, to_ms


def test_pair_can_supply_market_profile_with_separate_backtest_stubs(tmp_path):
    pair = tmp_path / "pair"
    pair.mkdir()
    bundled = pair / "sdk"
    bundled.mkdir()
    built = tmp_path / "generated"
    built.mkdir()
    profile = {"operations": ["GetSnapshot"], "calendar_coverage": {}}
    (pair / "proxy.json").write_text(json.dumps({"channel": {"profile": profile}}))

    assert market_metadata(pair, "", "") == (bundled, profile)
    assert market_metadata(pair, built, "") == (built, None)
    assert protocol_directory(pair, "") == bundled
    published = tmp_path / "capabilities.json"
    published.write_text(json.dumps(profile))
    assert market_metadata("", built, published) == (built, profile)
    assert market_metadata("", built, "") == (built, None)
    with pytest.raises(ValueError):
        market_metadata(pair, "", published)


@pytest.mark.parametrize(("period", "minutes"), [("1m", 1), ("5m", 5)])
def test_qmt_minute_windows_use_trading_calendar_and_one_bounded_rpc(monkeypatch, period, minutes):
    import grpc
    import guanheng_app.qmt_market as market_module

    floor = date(2026, 10, 1)
    holiday = date(2026, 11, 11)
    now = midnight(date(2026, 11, 29))  # 周日
    monkeypatch.setattr(market_module, "utc_now", lambda: now)
    dates = [floor + timedelta(days=offset) for offset in range((now.date() - floor).days)]
    dates = [day for day in dates if day.weekday() < 5 and day != holiday]
    calls = []

    def day_number(day):
        return int(day.strftime("%Y%m%d"))

    def get_days(request, timeout):
        assert request.exchange == "SH" and timeout > 0
        return SimpleNamespace(days=[day_number(day) for day in dates
                                     if request.first_day <= day_number(day) <= request.last_day])

    def query_bars(request, timeout, metadata):
        bounds = SimpleNamespace(**request.range)
        calls.append((bounds.start_ms, bounds.end_ms))
        assert timeout > 0
        rows = []
        for day in dates:
            if day < dates[-20]:  # 更早窗口有交易日，但测试标的在该窗口没有缓存。
                continue
            for hour, minute in [(9, 30), (13, 0)]:
                session = datetime.combine(day, time(hour, minute), SH)
                for offset in range(minutes, 121, minutes):
                    stamp = to_ms(session + timedelta(minutes=offset))
                    if bounds.start_ms <= stamp < bounds.end_ms:
                        rows.append(SimpleNamespace(time=stamp // 1000, open=4, close=4, high=4, low=4, volume=10))
        return SimpleNamespace(bars=rows), SimpleNamespace(
            trailing_metadata=lambda: metadata + (('x-qmt-as-of-ms', str(request.as_of_ms or to_ms(now))),))

    market = QmtMarket.__new__(QmtMarket)
    market.grpc = grpc
    market.timeout = 5
    market.history_supported = True
    market.coverage = {"SH": (floor, now.date())}
    market.reference_pb = SimpleNamespace(TradingDaysRequest=SimpleNamespace)
    market.reference = SimpleNamespace(GetTradingDays=get_days)
    market.history_pb = SimpleNamespace(QueryBarsRequest=SimpleNamespace, BAR_PERIOD_MINUTE=1,
                                        BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    market.history = SimpleNamespace(QueryBars=SimpleNamespace(with_call=query_bars))

    latest = market.chart("510300.SH", period, 240, None, monotonic() + 5, trading_days=20)
    assert len(latest.candles) == 20 * 240 // minutes
    assert {bar.occurred_at.astimezone(SH).date() for bar in latest.candles} == set(dates[-20:])
    assert latest.minute_window.first_day == dates[-20]
    assert latest.minute_window.last_day == dates[-1]
    assert calls[0] == (to_ms(midnight(dates[-20])), to_ms(midnight(dates[-1] + timedelta(days=1))))
    assert len(calls) == 1

    before = latest.minute_window.previous_before
    assert before == midnight(dates[-20]) - timedelta(milliseconds=1)
    earlier = market.chart("510300.SH", period, 240, before, monotonic() + 5, trading_days=20)
    assert calls[-1][1] <= calls[0][0]
    assert earlier.minute_window.last_day == dates[-21]
    assert not earlier.data_available and earlier.native_source.coverage == "Partial"
    assert earlier.minute_window.previous_before is not None


def test_binary_history_uses_visible_content_for_chart_version(monkeypatch):
    import grpc
    import guanheng_app.qmt_market as module

    now = midnight(date(2026, 7, 2))
    monkeypatch.setattr(module, 'utc_now', lambda: now)
    market = QmtMarket.__new__(QmtMarket)
    market.grpc, market.timeout, market.history_supported = grpc, 5, True
    market.coverage = {'SH': (date(2026, 6, 1), now.date())}
    market.history_pb = SimpleNamespace(QueryBarsRequest=SimpleNamespace, BAR_PERIOD_MINUTE=1,
                                        BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    rows = [SimpleNamespace(time=int((now - timedelta(days=offset)).timestamp()), open=2, high=4,
                            low=1, close=3, volume=2) for offset in (2, 1)]
    def query(req, timeout, metadata):
        return SimpleNamespace(bars=rows), SimpleNamespace(
            trailing_metadata=lambda: metadata + (('x-qmt-as-of-ms', str(req.as_of_ms or to_ms(now))),))

    market.history = SimpleNamespace(QueryBars=SimpleNamespace(with_call=query))

    def version():
        chart = market.chart('510300.SH', '1d', 1, None, monotonic() + 3)
        assert chart.data_available and len(chart.candles) == 1
        assert chart.native_source.dataset_version == chart.native_source.content_id
        return chart.native_source.content_id

    original = version()
    rows[0].close = 2
    assert version() == original
    rows[-1].close = 4
    assert version() != original


def test_daily_closes_use_versioned_batch_and_keep_retry_for_each_request(monkeypatch):
    import grpc
    import guanheng_app.qmt_market as module
    from src.QmtAdapters.history.bars import BAR_METADATA

    previous = date(2026, 12, 21)
    today = previous + timedelta(days=1)
    now = midnight(today) + timedelta(hours=10)
    monkeypatch.setattr(module, 'utc_now', lambda: now)
    pauses = []
    monkeypatch.setattr(module, 'sleep', pauses.append)
    requests = []

    class Unavailable(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.UNAVAILABLE

    class TodayNotPublished(grpc.RpcError):
        def trailing_metadata(self):
            return (('x-qmt-error-code', 'CALENDAR_RANGE'),)

        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION

    def request(*, instruments, range, period, adjustment, as_of_ms):
        return SimpleNamespace(instruments=instruments, range=range, period=period,
                               adjustment=adjustment, as_of_ms=as_of_ms)

    def with_call(req, *, timeout, metadata):
        assert metadata == BAR_METADATA and timeout > 0
        assert req.period == 3 and req.adjustment == 0
        codes = [item['stock_code'] for item in req.instruments]
        requests.append((codes, req.range['end_ms']))
        if len(requests) == 1:
            raise Unavailable
        if req.range['end_ms'] > to_ms(midnight(today)):
            raise TodayNotPublished
        results = [SimpleNamespace(instrument=SimpleNamespace(stock_code=code),
                                   bars=[SimpleNamespace(time=int(midnight(previous).timestamp()), close=2.5)])
                   for code in codes]
        return SimpleNamespace(results=results), SimpleNamespace(
            trailing_metadata=lambda: BAR_METADATA + (('x-qmt-as-of-ms', str(to_ms(now))),))

    market = QmtMarket.__new__(QmtMarket)
    market.grpc, market.timeout, market.history_supported = grpc, 5, True
    market.coverage = {'SH': (previous, today), 'SZ': (previous, today)}
    market.history = SimpleNamespace(QueryBarsBatch=SimpleNamespace(with_call=with_call))
    market.history_pb = SimpleNamespace(QueryBarsBatchRequest=request, BAR_PERIOD_MINUTE=1,
                                        BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    symbols = ['510300.SH', '159915.SZ']
    assert market.daily_closes_batch(symbols, previous, monotonic() + 5) == {
        code: {20261221: 2.5} for code in symbols}
    assert requests == [(symbols, to_ms(now)), (symbols, to_ms(now)), (symbols, to_ms(midnight(today)))]
    assert pauses == [.5]


@pytest.mark.parametrize('reason', ['BAR_CLOCK_SKEW', 'BAR_PROTOCOL', None])
def test_market_never_drops_today_on_noncalendar_errors(monkeypatch, reason):
    import grpc
    from guanheng_app import qmt_market as module

    today = date(2026, 12, 22)
    yesterday = today - timedelta(days=1)
    now = midnight(today) + timedelta(hours=10)
    monkeypatch.setattr(module, 'utc_now', lambda: now)
    calls = []

    def fail(req, **kw):
        calls.append(req.range['end_ms'])
        error = grpc.RpcError()
        error.code = lambda: grpc.StatusCode.FAILED_PRECONDITION
        error.trailing_metadata = lambda: (('x-qmt-error-code', reason),) if reason else ()
        raise error

    market = QmtMarket.__new__(QmtMarket)
    market.grpc, market.timeout, market.history_supported = grpc, 5, True
    market.coverage = {'SH': (yesterday, today)}
    rpc = SimpleNamespace(with_call=fail)
    market.history = SimpleNamespace(QueryBarsBatch=rpc, QueryBars=rpc)
    market.history_pb = SimpleNamespace(QueryBarsBatchRequest=SimpleNamespace, QueryBarsRequest=SimpleNamespace,
                                        BAR_PERIOD_MINUTE=1, BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    chart = market.chart('510300.SH', '1d', 10, None, monotonic()+5)
    assert not chart.data_available
    if reason:
        match = '时钟' if reason == 'BAR_CLOCK_SKEW' else '协议'
        assert match in chart.missing_reason
        with pytest.raises(module.QmtHistoryError, match=match):
            market.daily_closes_batch(['510300.SH'], yesterday, monotonic()+5)
    else:
        assert market.daily_closes_batch(['510300.SH'], yesterday, monotonic()+5) == {}
    assert calls == [to_ms(now)] * 2


def test_daily_valuation_locks_first_cutoff_across_batches(monkeypatch):
    import grpc
    from guanheng_app import qmt_market as module

    now = midnight(date(2026, 12, 22)) + timedelta(hours=15)
    monkeypatch.setattr(module, 'utc_now', lambda: now)
    calls = []

    def query(req, *, metadata, timeout):
        calls.append(req.as_of_ms)
        cutoff = to_ms(now) - len(calls)
        reply = SimpleNamespace(results=[SimpleNamespace(instrument=SimpleNamespace(**s), bars=[])
                                         for s in req.instruments])
        return reply, SimpleNamespace(trailing_metadata=lambda: metadata + (('x-qmt-as-of-ms', str(cutoff)),))

    market = QmtMarket.__new__(QmtMarket)
    market.grpc, market.timeout, market.history_supported = grpc, 5, True
    market.coverage = {'SH': (now.date(), now.date())}
    market.history = SimpleNamespace(QueryBarsBatch=SimpleNamespace(with_call=query))
    market.history_pb = SimpleNamespace(QueryBarsBatchRequest=SimpleNamespace, BAR_PERIOD_MINUTE=1,
                                        BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    with pytest.raises(module.QmtHistoryError, match='协议'):
        market.daily_closes_batch([f'{i:06d}.SH' for i in range(17)], now.date(), monotonic()+5)
    assert calls == [0, to_ms(now) - 1]


def test_market_error_formats_without_history_sdk(monkeypatch):
    import grpc
    from guanheng_app import qmt_market as module

    def missing_sdk():
        raise module.QmtHistoryError('缺少 QMT K 线客户端')

    monkeypatch.setattr(module, '_bars_client', missing_sdk)
    market = QmtMarket.__new__(QmtMarket)
    market.grpc = grpc
    error = grpc.RpcError()
    error.code = lambda: grpc.StatusCode.FAILED_PRECONDITION
    assert market.error(error) == module.ERRORS['FAILED_PRECONDITION']
    error.trailing_metadata = lambda: (('x-qmt-error-code', 'BAR_CLOCK_SKEW'),)
    assert '时钟' in market.error(error)
