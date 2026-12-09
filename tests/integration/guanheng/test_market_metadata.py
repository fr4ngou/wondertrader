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
    assert market_metadata(pair, built, "") == (built, profile)
    assert protocol_directory(pair, "") == bundled
    published = tmp_path / "capabilities.json"
    published.write_text(json.dumps(profile))
    assert market_metadata("", built, published) == (built, profile)
    with pytest.raises(ValueError):
        market_metadata("", built, "")
    with pytest.raises(ValueError):
        market_metadata(pair, "", published)


@pytest.mark.parametrize(("period", "minutes"), [("1m", 1), ("5m", 5)])
def test_qmt_minute_windows_use_trading_calendar_and_keep_all_rpc_pages(monkeypatch, period, minutes):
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

    def query_bars(request, timeout):
        bounds = request.query.range
        cursor = request.query.page_token
        calls.append((bounds.start_ms, bounds.end_ms, cursor))
        assert timeout > 0 and not request.allow_download_if_missing
        rows = []
        for day in dates:
            if day < dates[-20]:  # 更早窗口有交易日，但测试标的在该窗口没有缓存。
                continue
            for hour, minute in [(9, 30), (13, 0)]:
                session = datetime.combine(day, time(hour, minute), SH)
                for offset in range(0, 120, minutes):
                    stamp = to_ms(session + timedelta(minutes=offset))
                    if bounds.start_ms <= stamp < bounds.end_ms:
                        rows.append(SimpleNamespace(start_ms=stamp, open=4, close=4, high=4, low=4, volume=10))
        offset = int(cursor or 0)
        end = offset + request.query.page_size
        return SimpleNamespace(bars=rows[offset:end], info=SimpleNamespace(
            source_version="a" * 64, gaps=not rows, next_page_token=str(end) if end < len(rows) else ""))

    def bars_request(*, query, **kwargs):
        return SimpleNamespace(query=SimpleNamespace(range=SimpleNamespace(**query["range"]),
                               page_size=query["page_size"], page_token=""), allow_download_if_missing=False, **kwargs)

    market = QmtMarket.__new__(QmtMarket)
    market.grpc = grpc
    market.timeout = 5
    market.history_supported = True
    market.coverage = {"SH": (floor, now.date())}
    market.reference_pb = SimpleNamespace(TradingDaysRequest=SimpleNamespace)
    market.reference = SimpleNamespace(GetTradingDays=get_days)
    market.history_pb = SimpleNamespace(QueryBarsRequest=bars_request, BAR_PERIOD_MINUTE=1,
                                        BAR_PERIOD_MINUTE_5=5, BAR_PERIOD_DAY=3, ADJUSTMENT_RAW=0)
    market.history = SimpleNamespace(QueryBars=query_bars)

    latest = market.chart("510300.SH", period, 240, None, monotonic() + 5, trading_days=20)
    assert len(latest.candles) == 20 * 240 // minutes
    assert {bar.occurred_at.astimezone(SH).date() for bar in latest.candles} == set(dates[-20:])
    assert latest.minute_window.first_day == dates[-20]
    assert latest.minute_window.last_day == dates[-1]
    assert calls[0] == (to_ms(midnight(dates[-20])), to_ms(midnight(dates[-1] + timedelta(days=1))), "")
    assert sum(bool(cursor) for _, _, cursor in calls) > 0

    before = latest.minute_window.previous_before
    assert before == midnight(dates[-20]) - timedelta(milliseconds=1)
    earlier = market.chart("510300.SH", period, 240, before, monotonic() + 5, trading_days=20)
    assert calls[-1][1] <= calls[0][0]
    assert earlier.minute_window.last_day == dates[-21]
    assert not earlier.data_available and earlier.native_source.coverage == "Partial"
    assert earlier.minute_window.previous_before is not None
