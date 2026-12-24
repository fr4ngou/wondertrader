"""Opt-in TA-Lib 0.8.4 stateful stream indicator chain tests for strategies.host.

Covers:
- Short-history caching & readiness (<, ==, > min_bars for SMA/EMA/MACD).
- Freeze enforcement, non-monotonic rejection, and unsupported period boundaries.
- Gap staging: later bar arriving after a missing intermediate bar is STAGED (never
  fed into EMA/MACD ahead of the gap), then bounded single backfill checks anchor
  coverage & slot continuity and replays missing bars chronologically (<= 1e-12 vs batch).
- Duplicate deduplication vs conflicting OHLCV BarConflictError.
- Multi-period alignment (m5 main + m15/d1 aux): lunch break, cross-day, overnight
  (offset > 0), slower-period inheritance before close, future bar rejection.
- Multi-symbol isolation (510300 + 510050), same indicator name bound independently per
  series, immutable snapshots (MappingProxyType), on_session_end persistence across
  trading days, unregister_series/reset_series isolation.
- Adapter integration: single main-series registration (no duplicate stra_prepare_bars /
  reads / subs), observe_only & AllocationBatchCoordinator skip preservation.
- BBGO v2 vs TA-Lib 0.8.4 numerical comparison using hardcoded literal prices (no round()).
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
talib = pytest.importorskip("talib")

ROOT = Path(__file__).resolve().parents[3]
STRATEGIES_DIR = str(ROOT / "strategies")
if STRATEGIES_DIR not in sys.path:
    sys.path.insert(0, STRATEGIES_DIR)

from host.adapters import AllocationBatchCoordinator, GuardedHftContext, build_managed_cta_adapter
from host.indicators import (
    BarConflictError,
    BarStatus,
    IndicatorChain,
    IndicatorChainFrozenError,
    NonMonotonicBarError,
    SeriesKey,
    SessionCloseResolver,
)

# 45 independent hardcoded literal closes (no round(), no PRNG).
LITERAL_CLOSES: tuple[float, ...] = (
    3.512, 3.528, 3.504, 3.541, 3.569, 3.553, 3.588, 3.602, 3.575, 3.619,
    3.644, 3.621, 3.658, 3.683, 3.662, 3.697, 3.715, 3.689, 3.732, 3.758,
    3.741, 3.776, 3.794, 3.768, 3.811, 3.835, 3.809, 3.847, 3.872, 3.851,
    3.889, 3.914, 3.896, 3.927, 3.953, 3.938, 3.961, 3.944, 3.919, 3.902,
    3.926, 3.958, 3.979, 3.965, 4.001,
)


def _mk_bar(date: int, hhmm: int, close: float, vol: float = 1000.0) -> dict:
    raw_time = (date - 19900000) * 10000 + hhmm if hhmm > 0 else 0
    return {
        "date": date,
        "time": raw_time,
        "open": close - 0.005,
        "high": close + 0.010,
        "low": close - 0.010,
        "close": close,
        "vol": vol,
    }


def _install_mock_wtpy(monkeypatch):
    class BaseCtaStrategy:
        def __init__(self, name: str):
            self._name = name

        def name(self) -> str:
            return self._name

    monkeypatch.setitem(sys.modules, "wtpy", SimpleNamespace(BaseCtaStrategy=BaseCtaStrategy))


def test_short_history_caching_and_freeze_guard():
    resolver = SessionCloseResolver()
    chain = IndicatorChain(resolver=resolver)
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=60, is_main=True)
    h.bind_sma("sma10", 10).bind_ema("ema10", 10).bind_macd("macd", 12, 26, 9)

    days = [20240102]
    while len(days) < len(LITERAL_CLOSES):
        days.append(resolver.next_trading_day(days[-1]))

    # First 9 bars: SMA10, EMA10, MACD all unready (cached, NaN).
    for i in range(9):
        snap, st = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(days[i], 0, LITERAL_CLOSES[i]))
        assert st == BarStatus.ACCEPTED
        assert snap is not None
        assert not snap.sma["sma10"].ready and math.isnan(snap.sma["sma10"].value)
        assert not snap.ema["ema10"].ready and math.isnan(snap.ema["ema10"].value)
        assert not snap.macd["macd"].ready and math.isnan(snap.macd["macd"].hist)
        assert not snap.all_ready

    # Cannot bind after freeze.
    with pytest.raises(IndicatorChainFrozenError):
        h.bind_sma("late_sma", 5)

    # Bar 10: SMA10 & EMA10 become ready; MACD still needs 34 bars.
    snap10, _ = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(days[9], 0, LITERAL_CLOSES[9]))
    assert snap10 is not None
    assert snap10.sma["sma10"].ready
    assert snap10.ema["ema10"].ready
    assert not snap10.macd["macd"].ready
    assert not snap10.all_ready

    # Feed bars 11..33 -> MACD still unready.
    for i in range(10, 33):
        snap, _ = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(days[i], 0, LITERAL_CLOSES[i]))
        assert snap is not None and not snap.macd["macd"].ready

    # Bar 34 -> MACD becomes ready and matches batch TA-Lib <= 1e-12.
    snap34, _ = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(days[33], 0, LITERAL_CLOSES[33]))
    assert snap34 is not None and snap34.all_ready
    arr34 = np.asarray(LITERAL_CLOSES[:34], dtype=np.float64)
    dif_b, sig_b, hist_b = talib.MACD(arr34, fastperiod=12, slowperiod=26, signalperiod=9)
    assert abs(snap34.sma["sma10"].value - float(talib.SMA(arr34, 10)[-1])) <= 1e-12
    assert abs(snap34.ema["ema10"].value - float(talib.EMA(arr34, 10)[-1])) <= 1e-12
    assert abs(snap34.macd["macd"].dif - float(dif_b[-1])) <= 1e-12
    assert abs(snap34.macd["macd"].signal - float(sig_b[-1])) <= 1e-12
    assert abs(snap34.macd["macd"].hist - float(hist_b[-1])) <= 1e-12

    # Feed remaining bars through bar 45 and verify exact stream == batch.
    for i in range(34, len(LITERAL_CLOSES)):
        snap, _ = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(days[i], 0, LITERAL_CLOSES[i]))
        arr = np.asarray(LITERAL_CLOSES[: i + 1], dtype=np.float64)
        dif_b, sig_b, hist_b = talib.MACD(arr, 12, 26, 9)
        assert abs(snap.sma["sma10"].value - float(talib.SMA(arr, 10)[-1])) <= 1e-12
        assert abs(snap.ema["ema10"].value - float(talib.EMA(arr, 10)[-1])) <= 1e-12
        assert abs(snap.macd["macd"].dif - float(dif_b[-1])) <= 1e-12
        assert abs(snap.macd["macd"].signal - float(sig_b[-1])) <= 1e-12
        assert abs(snap.macd["macd"].hist - float(hist_b[-1])) <= 1e-12

    # Snapshot maps are immutable.
    with pytest.raises(TypeError):
        snap.sma["injected"] = snap.sma["sma10"]  # type: ignore[index]


def test_unsupported_periods_and_non_monotonic_rejected():
    chain = IndicatorChain()
    for bad in ("m", "d", "d2", "w1", "mn1", "s5", "0m", ""):
        with pytest.raises(ValueError):
            chain.register_series("SSE.ETF.510300", bad)

    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=20)
    h.bind_sma("ma", 5)
    with pytest.raises(NonMonotonicBarError):
        chain.warmup(
            h.key,
            [_mk_bar(20240102, 940, 3.5), _mk_bar(20240102, 935, 3.51)],
        )


def test_gap_staging_bounded_backfill_matches_continuous_stream():
    resolver = SessionCloseResolver()
    chain = IndicatorChain(resolver=resolver)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=50, is_main=True)
    h.bind_sma("ma", 5).bind_ema("ema", 5).bind_macd("macd", 4, 8, 3)

    # First 12 m5 slots of 20240102: 09:35 .. 10:30 (MACD(4,8,3) needs 8+3-1 = 10 bars).
    slots = resolver.close_labels_for_trading_day(20240102, "m5")[:12]
    all_bars = [_mk_bar(lbl // 10000, lbl % 10000, LITERAL_CLOSES[i]) for i, lbl in enumerate(slots)]

    # Warm up first 8 bars (09:35..10:10).
    snap8, ok = chain.warmup(h.key, all_bars[:8])
    assert ok and snap8 is not None
    prev_ema = snap8.ema["ema"].value

    # Drop index 8 and 9; deliver index 10 directly via on_bar -> MUST BE STAGED, NOT FED!
    snap_gap, status = chain.on_bar("SSE.ETF.510300", "m5", all_bars[10])
    assert status == BarStatus.STAGED_GAP
    assert snap_gap is not None
    assert snap_gap.close_time == all_bars[7]["date"] * 10000 + (all_bars[7]["time"] % 10000)
    assert snap_gap.ema["ema"].value == prev_ema  # EMA untouched!
    assert chain.stats.staged_gaps == 1

    # Duplicate staged bar with same OHLCV is deduped; conflicting OHLCV raises BarConflictError.
    _, dup_st = chain.on_bar("SSE.ETF.510300", "m5", dict(all_bars[10]))
    assert dup_st == BarStatus.DUPLICATE
    bad_staged = dict(all_bars[10], close=all_bars[10]["close"] + 0.123)
    with pytest.raises(BarConflictError):
        chain.on_bar("SSE.ETF.510300", "m5", bad_staged)

    # Incomplete backfill (missing index 9) skips turn and does NOT advance EMA/MACD.
    calls = []

    def incomplete_get(code, period, count, is_main):
        calls.append((code, period, count, is_main))
        return [all_bars[7], all_bars[8], all_bars[10]]  # missing all_bars[9]

    aligned, view = chain.sync_before_calculate(20240102, slots[10] % 10000, incomplete_get)
    assert not aligned
    assert len(calls) == 1  # single bounded attempt
    assert view[h.key].ema["ema"].value == prev_ema

    # Complete backfill replays 8, 9, 10 chronologically and matches batch <= 1e-12.
    def complete_get(code, period, count, is_main):
        calls.append((code, period, count, is_main))
        return all_bars[:11]

    aligned2, view2 = chain.sync_before_calculate(20240102, slots[10] % 10000, complete_get)
    assert aligned2
    assert len(calls) == 2
    snap_ok = view2[h.key]
    arr11 = np.asarray(LITERAL_CLOSES[:11], dtype=np.float64)
    assert abs(snap_ok.sma["ma"].value - float(talib.SMA(arr11, 5)[-1])) <= 1e-12
    assert abs(snap_ok.ema["ema"].value - float(talib.EMA(arr11, 5)[-1])) <= 1e-12
    dif_b, sig_b, hist_b = talib.MACD(arr11, 4, 8, 3)
    assert snap_ok.macd["macd"].ready
    assert abs(snap_ok.macd["macd"].dif - float(dif_b[-1])) <= 1e-12
    assert abs(snap_ok.macd["macd"].signal - float(sig_b[-1])) <= 1e-12
    assert abs(snap_ok.macd["macd"].hist - float(hist_b[-1])) <= 1e-12


def test_duplicate_dedup_conflict_and_future_rejection():
    chain = IndicatorChain()
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    h.bind_sma("ma", 3)
    b1 = _mk_bar(20240102, 935, 3.512)
    b2 = _mk_bar(20240102, 940, 3.528)
    _, st1 = chain.on_bar("SSE.ETF.510300", "m5", b1, cutoff=202401020935)
    assert st1 == BarStatus.ACCEPTED

    # Exact duplicate -> DUPLICATE
    _, st_dup = chain.on_bar("SSE.ETF.510300", "m5", dict(b1), cutoff=202401020935)
    assert st_dup == BarStatus.DUPLICATE

    # Conflicting duplicate -> BarConflictError
    with pytest.raises(BarConflictError):
        chain.on_bar("SSE.ETF.510300", "m5", dict(b1, close=3.999), cutoff=202401020935)

    # Future bar rejected when cutoff < bar.close_time
    _, st_fut = chain.on_bar("SSE.ETF.510300", "m5", b2, cutoff=202401020935)
    assert st_fut == BarStatus.FUTURE_REJECTED
    assert chain.stats.future_rejected == 1

    # Late bar dropped
    _, st_late = chain.on_bar("SSE.ETF.510300", "m5", _mk_bar(20240102, 930, 3.5), cutoff=202401020940)
    assert st_late == BarStatus.LATE


def test_multi_period_lunch_cross_day_and_overnight_sessions():
    sessions = {
        "SD0930": {
            "name": "A-Share",
            "offset": 0,
            "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}],
        },
        "SHFE_N": {
            "name": "Night",
            "offset": 180,  # 21:00 shifts to 00:00 of next trading day
            "sections": [{"from": 2100, "to": 2300}, {"from": 900, "to": 1015}],
        },
    }
    resolver = SessionCloseResolver(sessions, trading_days=[20240102, 20240103, 20240104])

    # Lunch break jump for m5
    assert resolver.next_expected_close(202401021130, "m5", session_id="SD0930") == 202401021305
    # Cross-day jump for m5
    assert resolver.next_expected_close(202401021500, "m5", session_id="SD0930") == 202401030935
    # Slower period inheritance: at m5 turn 20240103 09:40, m15 uses prev day 15:00; d1 uses prev day.
    assert resolver.expected_closed_for_turn("m15", 20240103, 940, session_id="SD0930") == 202401021500
    assert resolver.expected_closed_for_turn("m15", 20240103, 945, session_id="SD0930") == 202401030945
    assert resolver.expected_closed_for_turn("d1", 20240103, 1455, session_id="SD0930") == 20240102
    assert resolver.expected_closed_for_turn("d1", 20240103, 1500, session_id="SD0930") == 20240103
    # Daily strategy clock (cur_time == 0) treats cur_date itself as closed.
    assert resolver.expected_closed_for_turn("d1", 20240103, 0, session_id="SD0930") == 20240103

    # Overnight session (offset > 0): 20240102 21:05 belongs to trading_day 20240103.
    n_labels = resolver.close_labels_for_trading_day(20240103, "m5", session_id="SHFE_N")
    assert n_labels[0] == 202401022105
    assert 202401022300 in n_labels
    assert 202401030905 in n_labels
    assert n_labels[-1] == 202401031015
    assert resolver.next_expected_close(202401022300, "m5", session_id="SHFE_N") == 202401030905


def test_multi_symbol_same_name_isolation_and_reset_unregister():
    chain = IndicatorChain()
    h1 = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=10)
    h2 = chain.register_series("SSE.ETF.510050", "d1", warmup_bars=10)
    # Identical indicator name "ma" bound independently on each series.
    h1.bind_sma("ma", 3)
    h2.bind_sma("ma", 5)

    for i in range(6):
        d = 20240102 + i
        chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(d, 0, 1.0 + i))
        chain.on_bar("SSE.ETF.510050", "d1", _mk_bar(d, 0, 10.0 + i * 2.0))

    s1 = chain.snapshot("SSE.ETF.510300", "d1")
    s2 = chain.snapshot("SSE.ETF.510050", "d1")
    assert s1 is not None and s2 is not None
    assert abs(s1.sma["ma"].value - (4.0 + 5.0 + 6.0) / 3.0) <= 1e-12
    assert abs(s2.sma["ma"].value - (12.0 + 14.0 + 16.0 + 18.0 + 20.0) / 5.0) <= 1e-12

    # Reset h1 does not affect h2.
    chain.reset_series(h1.key)
    assert chain.snapshot(h1.key) is None
    assert chain.snapshot(h2.key) is not None
    assert abs(chain.snapshot(h2.key).sma["ma"].value - 16.0) <= 1e-12

    # Unregister h1 does not affect h2.
    chain.unregister_series(h1.key)
    assert chain.series_keys() == [h2.key]
    assert chain.snapshot(h2.key) is not None


def test_adapter_single_main_registration_session_persistence_and_skips(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    events = []

    class Strategy:
        def name(self):
            return "ind_single_main"

        def on_init(self, ctx):
            # Single main-series registration delegates into stra_prepare_bars / MainBars ONCE.
            h = ctx.indicators.register_series("SSE.ETF.510300", "d1", warmup_bars=10, is_main=True)
            h.bind_sma("ma", 3).bind_ema("ema", 3)

        def on_session_end(self, ctx, cur_tdate):
            events.append(("session_end", cur_tdate))

        def on_calculate(self, ctx):
            snap = ctx.indicators.snapshot("SSE.ETF.510300", "d1")
            events.append(("calc", snap.close_time, snap.sma["ma"].value, snap.all_ready))
            ctx.stra_set_position("SSE.ETF.510300", 100, "entry")

    class FakeCtx:
        def __init__(self):
            self.prepare_calls = []
            self.log_msgs = []
            self.writes = []
            self._date = 20240102
            self._time = 0

        def stra_prepare_bars(self, code, period, count, is_main=False):
            self.prepare_calls.append((code, period, count, is_main))

        def stra_get_bars(self, code, period, count, is_main=False):
            return []

        def stra_get_date(self):
            return self._date

        def stra_get_time(self):
            return self._time

        def stra_log_text(self, msg):
            self.log_msgs.append(msg)

        def stra_set_position(self, code, qty, tag="", lp=0.0, sp=0.0):
            self.writes.append((code, qty, tag))

    class FakeHeartbeat:
        def __init__(self):
            self.decisions = []
            self.stop = SimpleNamespace(is_set=lambda: False)

        def enter_callback(self):
            return True

        def leave_callback(self):
            return None

        def decision(self, d):
            self.decisions.append(d)

        def update(self, **kw):
            return None

    class FakeGroup:
        def books(self):
            return {"ind_single_main": SimpleNamespace(positions={})}

    class FakeChannel:
        def __init__(self):
            from threading import Lock
            self.lock = Lock()
            self.group = FakeGroup()

    hb = FakeHeartbeat()
    coord = AllocationBatchCoordinator(
        channel=FakeChannel(),
        member_ids=["ind_single_main"],
        std_code="SSE.ETF.510300",
        lot=100,
        allow_write_fn=lambda: False,
    )
    adapter = build_managed_cta_adapter(
        Strategy(),
        mode="online",
        observe_only=True,
        heartbeat=hb,
        allow_write_fn=lambda: False,
        allocation=coord,
        member_id="ind_single_main",
    )
    raw = FakeCtx()
    adapter.on_init(raw)
    assert len(raw.prepare_calls) == 1
    assert raw.prepare_calls[0] == ("SSE.ETF.510300", "d1", 10, True)

    # Bar 1, 2, session_end (MUST NOT reset continuous indicator), bar 3 -> ready!
    adapter.on_bar(raw, "SSE.ETF.510300", "d1", _mk_bar(20240102, 0, 10.0))
    raw._date = 20240103
    adapter.on_bar(raw, "SSE.ETF.510300", "d1", _mk_bar(20240103, 0, 11.0))
    adapter.on_session_end(raw, 20240103)
    raw._date = 20240104
    adapter.on_bar(raw, "SSE.ETF.510300", "d1", _mk_bar(20240104, 0, 12.0))
    adapter.on_calculate(raw)

    calc_ev = [e for e in events if e[0] == "calc"]
    assert len(calc_ev) == 1
    assert calc_ev[0] == ("calc", 20240104, 11.0, True)
    # observe_only blocks real write to raw_ctx
    assert raw.writes == []
    assert any("[observe_only]" in m for m in raw.log_msgs)
    assert hb.decisions == ["evaluated"]

    # Next day missing bar -> sync fails -> skipped decision + AllocationBatchCoordinator notified!
    raw._date = 20240105
    adapter.on_calculate(raw)
    assert hb.decisions == ["evaluated", "skipped"]
    assert coord._tainted_slot == (20240105, 0)

    # Final shutdown releases handles.
    adapter.close_indicators()


def test_bbgo_vs_talib_numerical_reference_note():
    """Explicitly document EMA/MACD seed differences vs BBGO v2 (SMA matches identically).

    - BBGO v2 EMA seeds with first bar close (y[0] = x[0]).
    - TA-Lib 0.8.4 EMA seeds with SMA of first ``window`` closes (y[window-1] = mean(x[:window])).
    - Therefore SMA matches <= 1e-12, while EMA/MACD converge asymptotically but differ on short windows.
    """
    closes = LITERAL_CLOSES[:40]
    arr = np.asarray(closes, dtype=np.float64)
    w = 10
    k = 2.0 / (w + 1.0)
    bbgo_ema = closes[0]
    for px in closes[1:]:
        bbgo_ema = px * k + bbgo_ema * (1.0 - k)
    talib_ema = float(talib.EMA(arr, w)[-1])
    bbgo_sma = sum(closes[-w:]) / w
    talib_sma = float(talib.SMA(arr, w)[-1])

    assert abs(bbgo_sma - talib_sma) <= 1e-12
    # Difference is measurable and expected (not assumed equal).
    assert abs(bbgo_ema - talib_ema) > 0.0
    assert abs(bbgo_ema - talib_ema) < 0.05


def test_hft_context_does_not_expose_indicators():
    assert not hasattr(GuardedHftContext, "indicators")


def test_future_last_close_never_aligned_or_exposed_and_daily_cutoff(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    # 1) sync_before_calculate must NEVER expose a snapshot with last_close > expected.
    chain = IndicatorChain()
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=10, is_main=True)
    h.bind_sma("ma", 2)
    b1 = _mk_bar(20240102, 935, 3.51)
    b2 = _mk_bar(20240102, 940, 3.52)
    chain.on_bar("SSE.ETF.510300", "m5", b1)
    chain.on_bar("SSE.ETF.510300", "m5", b2)

    aligned, view = chain.sync_before_calculate(
        20240102, 935, lambda code, period, count, is_main: []
    )
    assert not aligned
    assert h.key not in view
    assert chain.snapshot(h.key) is None
    assert chain.stats.future_rejected >= 1
    chain.clear_turn_view()

    # 2) Staged future bar cannot drain past cutoff in on_bar.
    c2 = IndicatorChain()
    h2 = c2.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    h2.bind_sma("ma", 2)
    c2.on_bar("SSE.ETF.510300", "m5", _mk_bar(20240102, 935, 3.50), cutoff=202401020935)
    _, st_gap = c2.on_bar("SSE.ETF.510300", "m5", _mk_bar(20240102, 945, 3.54), cutoff=202401020945)
    assert st_gap == BarStatus.STAGED_GAP
    # Deliver 09:40 with cutoff=09:40 -> 09:45 MUST remain staged (not drained past cutoff!).
    snap_cut, st_acc = c2.on_bar("SSE.ETF.510300", "m5", _mk_bar(20240102, 940, 3.52), cutoff=202401020940)
    assert st_acc == BarStatus.ACCEPTED
    assert snap_cut is not None and snap_cut.close_time == 202401020940

    # 3) Adapter daily cutoff rejects same-day d1 bar at intraday 14:55 and accepts at 15:00.
    class _S:
        def name(self):
            return "d1_cutoff"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "d1", warmup_bars=10).bind_sma("ma", 2)

    class _Ctx:
        def __init__(self, d, t):
            self._d = d
            self._t = t

        def stra_get_date(self):
            return self._d

        def stra_get_time(self):
            return self._t

        def stra_get_bars(self, code, period, count, is_main=False):
            return []

    ad = build_managed_cta_adapter(_S(), mode="backtest")
    raw = _Ctx(20240103, 1455)
    ad.on_init(raw)
    ad.on_bar(raw, "SSE.ETF.510300", "d1", _mk_bar(20240103, 0, 3.60))
    assert ad._indicators.snapshot("SSE.ETF.510300", "d1") is None
    assert ad._indicators.stats.future_rejected == 1
    raw._t = 1500
    ad.on_bar(raw, "SSE.ETF.510300", "d1", _mk_bar(20240103, 0, 3.60))
    snap_ok = ad._indicators.snapshot("SSE.ETF.510300", "d1")
    assert snap_ok is not None and snap_ok.close_time == 20240103


def test_daily_gap_detection_sparse_mode_and_bounded_staged():
    resolver = SessionCloseResolver(trading_days=[20240102, 20240103, 20240104, 20240105])
    # 1) Default strict mode catches missing whole daily trading day.
    chain = IndicatorChain(resolver=resolver)
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=10, is_main=True)
    h.bind_sma("ma", 2).bind_ema("ema", 2)
    b_02 = _mk_bar(20240102, 0, 10.0)
    b_03 = _mk_bar(20240103, 0, 11.0)
    b_04 = _mk_bar(20240104, 0, 12.0)
    b_05 = _mk_bar(20240105, 0, 13.0)
    chain.warmup(h.key, [b_02, b_03])
    ema_03 = chain.snapshot(h.key).ema["ema"].value

    # Backfill misses 20240104 -> must skip and keep EMA untouched.
    ok, _ = chain.sync_before_calculate(20240105, 0, lambda *_: [b_02, b_03, b_05])
    assert not ok
    assert chain.snapshot(h.key).ema["ema"].value == ema_03

    # Full backfill recovers cleanly.
    ok2, view2 = chain.sync_before_calculate(20240105, 0, lambda *_: [b_02, b_03, b_04, b_05])
    assert ok2
    assert view2[h.key].close_time == 20240105
    assert abs(view2[h.key].sma["ma"].value - 12.5) <= 1e-12

    # 2) Explicit allow_sparse_bars=True commits only real bars (never fabricates fake bars).
    sc = IndicatorChain(resolver=resolver)
    hs = sc.register_series("SSE.ETF.510300", "d1", warmup_bars=10, allow_sparse_bars=True)
    hs.bind_sma("ma", 2)
    sc.warmup(hs.key, [b_02, b_03])
    ok_s, view_s = sc.sync_before_calculate(20240105, 0, lambda *_: [b_02, b_03, b_05])
    assert ok_s
    assert abs(view_s[hs.key].sma["ma"].value - 12.0) <= 1e-12  # avg(11.0, 13.0), no fake 04 bar

    # 3) Bounded staged buffer evicts oldest staged bars when cap exceeded.
    bc = IndicatorChain(resolver=resolver, max_staged_bars=3)
    hb = bc.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    hb.bind_sma("ma", 2)
    slots = resolver.close_labels_for_trading_day(20240102, "m5")[:8]
    bc.on_bar("SSE.ETF.510300", "m5", _mk_bar(slots[0] // 10000, slots[0] % 10000, 3.50))
    for i in range(2, 7):
        _, st = bc.on_bar("SSE.ETF.510300", "m5", _mk_bar(slots[i] // 10000, slots[i] % 10000, 3.50 + i * 0.01))
        assert st == BarStatus.STAGED_GAP
    assert len(bc._series[hb.key].staged) == 3
    assert bc.stats.staged_evicted == 2


def test_align_by_section_overnight_and_invalid_session_specs():
    sessions = {
        "SD0930": {
            "name": "A-Share",
            "offset": 0,
            "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}],
        },
        "FN0100": {
            "name": "FuturesNight",
            "offset": 300,
            "sections": [
                {"from": 2100, "to": 100},
                {"from": 900, "to": 1015},
                {"from": 1030, "to": 1130},
                {"from": 1330, "to": 1500},
            ],
        },
    }
    tds = [20240105, 20240108, 20240109]
    r_default = SessionCloseResolver(sessions, trading_days=tds)
    r_sec = SessionCloseResolver(sessions, trading_days=tds, align_by_section=True)
    assert r_default.align_by_section is False

    # Non-dividing m45 crossing lunch break: WT default vs align_by_section=True.
    assert r_default.close_labels_for_trading_day(20240108, "m45", "SD0930") == [
        202401081015, 202401081100, 202401081315, 202401081400, 202401081445, 202401081500
    ]
    assert r_sec.close_labels_for_trading_day(20240108, "m45", "SD0930") == [
        202401081015, 202401081100, 202401081130, 202401081345, 202401081430, 202401081500
    ]

    # Overnight FN0100 across weekend (Fri 20240105 -> Sat 20240106 -> Mon 20240108).
    fn_labels = r_default.close_labels_for_trading_day(20240108, "m5", "FN0100")
    assert fn_labels[0] == 202401052105
    assert 202401052355 in fn_labels
    assert 202401060000 in fn_labels
    assert 202401060100 in fn_labels
    assert 202401080905 in fn_labels
    assert fn_labels[-1] == 202401081500
    assert r_default.next_expected_close(202401052355, "m5", session_id="FN0100") == 202401060000
    assert r_default.next_expected_close(202401060100, "m5", session_id="FN0100") == 202401080905

    # Invalid/unsupported session specs explicitly rejected with ValueError.
    bad_specs = [
        {"BAD": {"offset": -10, "sections": [{"from": 930, "to": 1500}]}},
        {"BAD": {"offset": 0, "sections": []}},
        {"BAD": {"offset": 0, "sections": [{"from": 2100, "to": 100}]}},
        {"BAD": {"offset": 0, "sections": [{"from": 930, "to": 1130}, {"from": 1100, "to": 1500}]}},
        {"BAD": {"offset": 0, "sections": [{"from": 2500, "to": 1500}]}},
    ]
    for spec in bad_specs:
        with pytest.raises(ValueError):
            SessionCloseResolver(spec).close_labels_for_trading_day(20240108, "m5", "BAD")


def test_qfq_hfq_none_adjustment_isolation():
    chain = IndicatorChain()
    h_none = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=10)
    h_qfq = chain.register_series("SSE.ETF.510300-", "d1", warmup_bars=10)
    h_hfq = chain.register_series("SSE.ETF.510300+", "d1", warmup_bars=10)
    assert (h_none.key.wt_code, h_qfq.key.wt_code, h_hfq.key.wt_code) == (
        "SSE.ETF.510300", "SSE.ETF.510300-", "SSE.ETF.510300+"
    )
    h_none.bind_sma("ma", 2)
    h_qfq.bind_sma("ma", 2)
    h_hfq.bind_sma("ma", 2)

    for d, px_n, px_q, px_h in ((20240102, 10.0, 9.0, 12.0), (20240103, 12.0, 11.0, 16.0)):
        chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(d, 0, px_n))
        chain.on_bar("SSE.ETF.510300-", "d1", _mk_bar(d, 0, px_q))
        chain.on_bar("SSE.ETF.510300+", "d1", _mk_bar(d, 0, px_h))

    # Cross-day QFQ stages the next-day bar until sync_before_calculate verifies the anchor.
    qfq_bars = [_mk_bar(20240102, 0, 9.0), _mk_bar(20240103, 0, 11.0)]
    ok_sync, _ = chain.sync_before_calculate(
        20240103, 0, lambda code, period, count, is_main: qfq_bars if code.endswith("-") else []
    )
    assert ok_sync
    chain.clear_turn_view()

    assert chain.snapshot("SSE.ETF.510300", "d1").sma["ma"].value == pytest.approx(11.0)
    assert chain.snapshot("SSE.ETF.510300-", "d1").sma["ma"].value == pytest.approx(10.0)
    assert chain.snapshot("SSE.ETF.510300+", "d1").sma["ma"].value == pytest.approx(14.0)


def test_warmup_below_64_and_online_period_guard(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    # 1) _backfill_limit must NOT inflate warmup_bars=12 to 64 when unanchored.
    chain = IndicatorChain()
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=12)
    h.bind_sma("ma", 5)
    assert chain._backfill_limit(chain._series[h.key]) == 12

    # 2) Online adapter with online_bars_fn rejects unsupported main period (m15) explicitly.
    class _S:
        def name(self):
            return "bad_online_p"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "m15", warmup_bars=10, is_main=True)

    ad = build_managed_cta_adapter(_S(), mode="online", online_bars_fn=lambda *_: None)
    with pytest.raises(ValueError, match="online_bars"):
        ad.on_init(SimpleNamespace(stra_get_date=lambda: 0, stra_get_time=lambda: 0))


def test_overnight_midnight_and_strict_calendar_session_errors():
    sessions = {
        "SD0930": {"offset": 0, "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}]},
        "FN0100": {
            "offset": 300,
            "sections": [
                {"from": 2100, "to": 100},
                {"from": 900, "to": 1015},
                {"from": 1030, "to": 1130},
                {"from": 1330, "to": 1500},
            ],
        },
    }
    r = SessionCloseResolver(sessions, trading_days=[20240105, 20240108, 20240109])
    # Midnight during overnight session on Sat 20240106 MUST NOT return unclosed 20240106.
    assert r.expected_closed_for_turn("d1", 20240106, 0, session_id="FN0100") == 20240105
    # Out-of-range trading_days raises ValueError (no bogus +-32 day fallthrough).
    with pytest.raises(ValueError):
        r.prev_trading_day(20240105)
    with pytest.raises(ValueError):
        r.next_trading_day(20240109)
    # Explicit unknown session_id raises KeyError (no silent SD0930 fallback).
    with pytest.raises(KeyError):
        r.close_labels_for_trading_day(20240108, "m5", "UNKNOWN_SESS")


def test_dedup_failed_backfill_eviction_order_init_continuity_and_frozen_purge():
    resolver = SessionCloseResolver(trading_days=[20240102, 20240103, 20240104, 20240105])
    # 1) dedup_failed_backfill suppresses repeated failed polls on post-warmup gap.
    chain = IndicatorChain(resolver=resolver, dedup_failed_backfill=True)
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=10)
    h.bind_sma("ma", 2)
    b02, b03, b04, b05 = (_mk_bar(d, 0, px) for d, px in (
        (20240102, 10.0), (20240103, 11.0), (20240104, 12.0), (20240105, 13.0)
    ))
    chain.warmup(h.key, [b02, b03])
    calls = 0

    def _gap_get(*_):
        nonlocal calls
        calls += 1
        return [b02, b03, b05]  # missing b04

    ok1, _ = chain.sync_before_calculate(20240105, 0, _gap_get)
    ok2, _ = chain.sync_before_calculate(20240105, 0, _gap_get)
    assert not ok1 and not ok2 and calls == 1

    # Explicit reset_series recovers cleanly once full data arrives.
    chain.reset_series(h.key)
    ok3, v3 = chain.sync_before_calculate(20240105, 0, lambda *_: [b02, b03, b04, b05])
    assert ok3 and v3[h.key].sma["ma"].value == pytest.approx(12.5)

    # 2) max_staged_bars evicts FURTHEST bar so closest bar drains when missing slot arrives.
    mc = IndicatorChain(resolver=resolver, max_staged_bars=2)
    hm = mc.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    hm.bind_sma("ma", 2)
    slots = resolver.close_labels_for_trading_day(20240102, "m5")[:6]
    bars = [_mk_bar(lbl // 10000, lbl % 10000, 3.5 + i * 0.01) for i, lbl in enumerate(slots)]
    mc.on_bar("SSE.ETF.510300", "m5", bars[0])
    mc.on_bar("SSE.ETF.510300", "m5", bars[2])  # staged
    mc.on_bar("SSE.ETF.510300", "m5", bars[3])  # staged
    mc.on_bar("SSE.ETF.510300", "m5", bars[4])  # beyond furthest -> dropped, keeps [2, 3]
    snap_drain, st_drain = mc.on_bar("SSE.ETF.510300", "m5", bars[1])
    assert st_drain == BarStatus.ACCEPTED
    assert snap_drain is not None and snap_drain.close_time == slots[3]

    # 3) Initial warmup via sync_before_calculate rejects internal gaps unless allow_sparse_bars=True.
    ic = IndicatorChain(resolver=resolver)
    hi = ic.register_series("SSE.ETF.510300", "d1", warmup_bars=10)
    hi.bind_sma("ma", 2)
    ok_init, _ = ic.sync_before_calculate(20240105, 0, lambda *_: [b02, b03, b05])
    assert not ok_init and ic.snapshot(hi.key) is None

    # 4) unregister_series / reset_series purge _frozen_view immediately.
    chain.sync_before_calculate(20240105, 0, lambda *_: [])
    assert chain.snapshot(h.key) is not None
    chain.reset_series(h.key)
    assert chain.snapshot(h.key) is None
    chain.unregister_series(h.key)
    assert chain.snapshot(h.key) is None


def test_replay_trace_zero_side_effect_and_on_tick_warmup(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    trace_calls = []

    class FakeReplay:
        def bar(self, *args):
            trace_calls.append(args)

    class _Strat:
        def name(self):
            return "trace_iso"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "d1", warmup_bars=10, is_main=True).bind_sma("ma", 2)

        def on_calculate(self, ctx):
            assert ctx.indicators.snapshot("SSE.ETF.510300", "d1").close_time == 20240103

    bars_data = [_mk_bar(20240102, 0, 3.5), _mk_bar(20240103, 0, 3.6)]

    class FakeBars:
        closes = [3.5, 3.6]
        opens = [3.5, 3.6]
        highs = [3.5, 3.6]
        lows = [3.5, 3.6]
        bartimes = [20240102, 20240103]

        def __iter__(self):
            return iter(bars_data)

    class FakeCtx:
        def __init__(self):
            self.sub_bar_ev = []

        def stra_prepare_bars(self, *a):
            pass

        def stra_sub_bar_events(self, code, period):
            self.sub_bar_ev.append((code, period))

        def stra_get_bars(self, *a):
            return FakeBars()

        def stra_get_date(self):
            return 20240103

        def stra_get_time(self):
            return 0

    ad = build_managed_cta_adapter(_Strat(), mode="backtest", replay_trace=FakeReplay())
    raw = FakeCtx()
    ad.on_init(raw)
    assert raw.sub_bar_ev == [("SSE.ETF.510300", "d1")]
    ad.on_calculate(raw)
    assert trace_calls == []  # internal indicator backfill never records ReplayTrace!
    assert ad._turn_bar_label == 20240103


def test_on_bar_lazy_warms_prior_history_before_first_commit(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    # Reproduce WT backtest delivering bar 1 (09:40) on_bar before bar 0 (09:35) is warmed.
    closes = (3.510, 3.522, 3.515, 3.534, 3.548, 3.539)
    times = (935, 940, 945, 950, 955, 1000)
    bars = [_mk_bar(20240102, t, px) for t, px in zip(times, closes)]

    class _Strat:
        def name(self):
            return "lazy_bar0"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=10, is_main=True).bind_sma(
                "sma5", 5
            ).bind_ema("ema5", 5)

    class _Ctx:
        def __init__(self):
            self._idx = 1

        def stra_prepare_bars(self, *a):
            pass

        def stra_get_date(self):
            return 20240102

        def stra_get_time(self):
            return times[self._idx]

        def stra_get_bars(self, code, period, count, is_main=False):
            return bars[: self._idx + 1]

    ad = build_managed_cta_adapter(_Strat(), mode="backtest")
    raw = _Ctx()
    ad.on_init(raw)
    for i in range(1, len(bars)):
        raw._idx = i
        ad.on_bar(raw, "SSE.ETF.510300", "m5", bars[i])

    snap = ad._indicators.snapshot("SSE.ETF.510300", "m5")
    assert snap is not None and snap.close_time == 202401021000
    arr = np.asarray(closes, dtype=np.float64)
    assert abs(snap.sma["sma5"].value - float(talib.SMA(arr, 5)[-1])) <= 1e-12
    assert abs(snap.ema["ema5"].value - float(talib.EMA(arr, 5)[-1])) <= 1e-12


def test_bind_talib_single_multi_input_and_outputs():
    resolver = SessionCloseResolver()
    chain = IndicatorChain(resolver=resolver)
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=60, is_main=True)
    h.bind_sma("sma5", 5).bind_ema("ema5", 5)
    h.bind_talib("rsi14", "RSI", timeperiod=14)
    h.bind_talib("stddev5", "STDDEV", timeperiod=5)
    h.bind_talib("ema5_hlc3", "EMA", price="hlc3", timeperiod=5)
    h.bind_talib("atr14", "ATR", timeperiod=14)
    h.bind_talib("adx14", "ADX", timeperiod=14)
    h.bind_talib("cci14", "CCI", timeperiod=14)
    h.bind_talib("obv", "OBV")
    h.bind_talib("mfi14", "MFI", timeperiod=14)
    h.bind_talib("sar", "SAR", acceleration=0.02, maximum=0.2)
    h.bind_talib("boll", "BBANDS", timeperiod=5, nbdevup=2.0, nbdevdn=2.0)
    h.bind_talib("stoch", "STOCH", fastk_period=5, slowk_period=3, slowd_period=3)
    h.bind_talib("macd_t", "MACD", fastperiod=4, slowperiod=8, signalperiod=3)
    h.bind_talib("aroon14", "AROON", timeperiod=14)

    days = [20240102]
    while len(days) < len(LITERAL_CLOSES):
        days.append(resolver.next_trading_day(days[-1]))

    opens = []
    highs = []
    lows = []
    closes = []
    vols = []
    bars = []
    for i, (d, px) in enumerate(zip(days, LITERAL_CLOSES)):
        o = px - 0.005 + (i % 3) * 0.002
        hi = px + 0.015 + (i % 4) * 0.003
        lo = px - 0.015 - (i % 5) * 0.002
        v = 10000.0 + i * 250.0
        opens.append(o)
        highs.append(hi)
        lows.append(lo)
        closes.append(px)
        vols.append(v)
        bars.append({"date": d, "time": 0, "open": o, "high": hi, "low": lo, "close": px, "vol": v})

    for i, b in enumerate(bars):
        snap, st = chain.on_bar("SSE.ETF.510300", "d1", b)
        assert st == BarStatus.ACCEPTED and snap is not None
        # Verify mirroring of bind_sma/bind_ema into snap.values
        assert snap.values["sma5"] == snap.sma["sma5"]
        assert snap.values["ema5"] == snap.ema["ema5"]

        # Verify pre-ready NaN / ready=False semantics
        if i < 14:
            assert not snap.values["rsi14"].ready and math.isnan(snap.values["rsi14"].value)
            assert not snap.values["atr14"].ready and math.isnan(snap.values["atr14"].value)
        if i < 4:
            assert not snap.multi["boll"].ready and math.isnan(snap.multi["boll"]["upperband"])

        oa = np.asarray(opens[: i + 1], dtype=np.float64)
        ha = np.asarray(highs[: i + 1], dtype=np.float64)
        la = np.asarray(lows[: i + 1], dtype=np.float64)
        ca = np.asarray(closes[: i + 1], dtype=np.float64)
        va = np.asarray(vols[: i + 1], dtype=np.float64)
        hlc3 = (ha + la + ca) / 3.0

        def _chk_scalar(key, ref):
            vs = snap.values[key]
            want = float(ref[-1])
            if math.isfinite(want):
                assert vs.ready, f"{key} should be ready at bar {i}"
                assert abs(vs.value - want) <= 1e-12, f"{key}@{i}: {vs.value} vs {want}"
            else:
                assert not vs.ready and math.isnan(vs.value)

        _chk_scalar("rsi14", talib.RSI(ca, 14))
        _chk_scalar("stddev5", talib.STDDEV(ca, 5))
        _chk_scalar("ema5_hlc3", talib.EMA(hlc3, 5))
        _chk_scalar("atr14", talib.ATR(ha, la, ca, 14))
        _chk_scalar("adx14", talib.ADX(ha, la, ca, 14))
        _chk_scalar("cci14", talib.CCI(ha, la, ca, 14))
        _chk_scalar("obv", talib.OBV(ca, va))
        _chk_scalar("mfi14", talib.MFI(ha, la, ca, va, 14))
        _chk_scalar("sar", talib.SAR(ha, la, acceleration=0.02, maximum=0.2))

        def _chk_multi(key, names, refs):
            ms = snap.multi[key]
            wants = tuple(float(r[-1]) for r in refs)
            if all(math.isfinite(w) for w in wants):
                assert ms.ready, f"{key} should be ready at bar {i}"
                for fn, w in zip(names, wants):
                    assert abs(ms[fn] - w) <= 1e-12, f"{key}.{fn}@{i}: {ms[fn]} vs {w}"
            else:
                assert not ms.ready

        _chk_multi("boll", ("upperband", "middleband", "lowerband"), talib.BBANDS(ca, 5, 2.0, 2.0))
        _chk_multi("stoch", ("slowk", "slowd"), talib.STOCH(ha, la, ca, 5, 3, 0, 3, 0))
        _chk_multi("macd_t", ("macd", "macdsignal", "macdhist"), talib.MACD(ca, 4, 8, 3))
        _chk_multi("aroon14", ("aroondown", "aroonup"), talib.AROON(ha, la, 14))

    assert snap.all_ready
    # MultiValueSnapshot.fields is immutable
    with pytest.raises(TypeError):
        snap.multi["boll"].fields["x"] = 1.0  # type: ignore[index]


def test_bind_talib_multi_input_gap_backfill_and_aligned_copy():
    resolver = SessionCloseResolver()
    chain = IndicatorChain(resolver=resolver)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=50, is_main=True)
    h.bind_talib("atr5", "ATR", timeperiod=5)
    h.bind_talib("boll", "BBANDS", timeperiod=5, nbdevup=2.0, nbdevdn=2.0)
    h.bind_talib("stoch", "STOCH", fastk_period=5, slowk_period=3, slowd_period=3)

    slots = resolver.close_labels_for_trading_day(20240102, "m5")[:16]
    all_bars = []
    for i, lbl in enumerate(slots):
        px = LITERAL_CLOSES[i]
        all_bars.append(
            {
                "date": lbl // 10000,
                "time": (lbl // 10000 - 19900000) * 10000 + (lbl % 10000),
                "open": px - 0.004,
                "high": px + 0.012 + (i % 3) * 0.004,
                "low": px - 0.011 - (i % 2) * 0.003,
                "close": px,
                "vol": 5000.0 + i * 100.0,
            }
        )

    chain.warmup(h.key, all_bars[:10])
    # Gap at index 10 & 11; deliver index 12 -> staged
    _, st_gap = chain.on_bar("SSE.ETF.510300", "m5", all_bars[12])
    assert st_gap == BarStatus.STAGED_GAP

    # Missing backfill preserves values/multi in reconstructed aligned=False snapshot!
    ok_miss, view_miss = chain.sync_before_calculate(20240102, slots[12] % 10000, lambda *_: all_bars[:10])
    assert not ok_miss
    assert not view_miss[h.key].aligned
    assert "atr5" in view_miss[h.key].values and view_miss[h.key].values["atr5"].ready
    assert "boll" in view_miss[h.key].multi and view_miss[h.key].multi["boll"].ready
    assert "stoch" in view_miss[h.key].multi and view_miss[h.key].multi["stoch"].ready

    # Full backfill replays 10, 11, 12 chronologically and matches batch <= 1e-12.
    ok_full, view_full = chain.sync_before_calculate(20240102, slots[12] % 10000, lambda *_: all_bars[:13])
    assert ok_full
    snap = view_full[h.key]
    ha = np.asarray([b["high"] for b in all_bars[:13]], dtype=np.float64)
    la = np.asarray([b["low"] for b in all_bars[:13]], dtype=np.float64)
    ca = np.asarray([b["close"] for b in all_bars[:13]], dtype=np.float64)
    assert abs(snap.values["atr5"].value - float(talib.ATR(ha, la, ca, 5)[-1])) <= 1e-12
    ub, mb, lb = talib.BBANDS(ca, 5, 2.0, 2.0)
    assert abs(snap.multi["boll"]["upperband"] - float(ub[-1])) <= 1e-12
    assert abs(snap.multi["boll"]["middleband"] - float(mb[-1])) <= 1e-12
    assert abs(snap.multi["boll"]["lowerband"] - float(lb[-1])) <= 1e-12
    sk, sd = talib.STOCH(ha, la, ca, 5, 3, 0, 3, 0)
    assert abs(snap.multi["stoch"]["slowk"] - float(sk[-1])) <= 1e-12
    assert abs(snap.multi["stoch"]["slowd"] - float(sd[-1])) <= 1e-12


def test_bind_talib_validation_and_per_series_required():
    chain = IndicatorChain()
    # Direct chain.bind_* without series must fail (per-series only).
    with pytest.raises(ValueError, match="series is required"):
        chain.bind_sma("ma5", 5)
    with pytest.raises(ValueError, match="series is required"):
        chain.bind_talib("rsi", "RSI", timeperiod=14)

    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=20)
    with pytest.raises(ValueError, match="unsupported TA-Lib stream"):
        h.bind_talib("bad", "NOT_A_REAL_FUNC")
    with pytest.raises(ValueError, match="unknown parameter"):
        h.bind_talib("rsi", "RSI", time_period=14)
    for multi in ("BETA", "CORREL", "ADD", "MAVP"):
        with pytest.raises(ValueError, match="multi-series"):
            h.bind_talib(multi.lower(), multi)
    with pytest.raises(ValueError, match="price override"):
        h.bind_talib("atr", "ATR", price="close", timeperiod=5)
    with pytest.raises(ValueError, match="unsupported price field"):
        h.bind_talib("ema", "EMA", price="vwap_magic", timeperiod=5)
    with pytest.raises(ValueError, match="must be a string"):
        h.bind_talib("ema", "EMA", price=123, timeperiod=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="boolean parameter"):
        h.bind_talib("ema", "EMA", timeperiod=True)
    with pytest.raises(ValueError, match=">= 1"):
        h.bind_talib("ema", "EMA", timeperiod=0)
    with pytest.raises(ValueError, match="fastperiod"):
        h.bind_talib("macd_bad", "MACD", fastperiod=20, slowperiod=10, signalperiod=5)

    # Full mapping protocol + immutability on MultiValueSnapshot
    from host.indicators import MultiValueSnapshot

    ms = MultiValueSnapshot(fields={"a": 1.0, "b": 2.0}, ready=True)
    assert len(ms) == 2 and list(ms) == ["a", "b"] and dict(ms.items()) == {"a": 1.0, "b": 2.0}
    assert list(ms.values()) == [1.0, 2.0] and ms.get("missing", -1.0) == -1.0 and "a" in ms
    with pytest.raises(TypeError):
        ms.fields["c"] = 3.0  # type: ignore[index]

    # settle / hold conflict detection
    b1 = _mk_bar(20240102, 0, 10.0)
    b2 = dict(b1, settle=9.9)
    b3 = dict(b1, hold=999.0)
    from host.indicators import _coerce_bar_value

    assert _coerce_bar_value("d1", b1).conflicts_with(_coerce_bar_value("d1", b2))
    assert _coerce_bar_value("d1", b1).conflicts_with(_coerce_bar_value("d1", b3))

    # Frozen check runs BEFORE talib reflection
    chain.freeze()
    with pytest.raises(IndicatorChainFrozenError):
        h.bind_talib("late", "NOT_EVEN_IMPORTED")


def _make_bar(label: int, close: float, vol: float = 1000.0) -> dict:
    return _mk_bar(label // 10000, label % 10000, close, vol=vol)


def test_wt_holidays_json_format_and_boundary_safety():
    """P0 regression: WT holidays.json uses {"CHINA": ["YYYYMMDD", ...]}, and
    queries outside calendar coverage must not crash with ValueError."""
    wt_hol = {"CHINA": ["20240101", "20240501", "20240502", "20240503"]}
    res = SessionCloseResolver(calendar=wt_hol)
    assert not res._is_trading_day(20240101)
    assert not res._is_trading_day(20240501)
    assert res._is_trading_day(20240102)
    assert res.prev_trading_day(20240102) == 20231229
    assert res.next_trading_day(20240430) == 20240506

    # Also support market_data calendar format without raising outside calendar_coverage
    md_cal = {
        "version": 1,
        "calendar_coverage": {"start": "2024-01-02", "end": "2024-01-05"},
        "calendar_weekday_closures": ["2024-01-01"],
    }
    res2 = SessionCloseResolver(calendar=md_cal)
    assert not res2._is_trading_day(20240101)
    # Boundary query before coverage start must NOT raise ValueError
    assert res2.prev_trading_day(20240102) == 20231229
    assert res2.next_trading_day(20240105) == 20240108


def test_backfill_limit_covers_gap_larger_than_warmup_bars():
    """P1 regression: gap larger than warmup_bars must not deadlock backfill."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res, max_backfill_bars=128)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    h.bind_sma("ma5", 5)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    # Warm up on first 10 bars
    init_bars = [_make_bar(lbl, 3.0 + i * 0.01) for i, lbl in enumerate(labels[:10])]
    snap, ok = chain.warmup(h.key, init_bars)
    assert ok and snap is not None and snap.close_time == labels[9]

    # Jump 20 bars ahead (> warmup_bars=10)
    target_idx = 29
    all_bars = [_make_bar(lbl, 3.0 + i * 0.01) for i, lbl in enumerate(labels[: target_idx + 1])]
    requested_limits: list[int] = []

    def get_bars(_code: str, _period: str, count: int, _is_main: bool):
        requested_limits.append(count)
        return all_bars[-count:]

    cur_date = labels[target_idx] // 10000
    cur_time = labels[target_idx] % 10000
    ok_sync, view = chain.sync_before_calculate(cur_date, cur_time, get_bars)
    assert ok_sync
    assert requested_limits[-1] >= 22
    assert view[h.key].close_time == labels[target_idx]
    assert view[h.key].aligned


def test_allow_sparse_bars_on_bar_does_not_stage_gap():
    """P1 regression: allow_sparse_bars=True must accept bars across gaps in on_bar."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=5, allow_sparse_bars=True)
    h.bind_sma("ma2", 2)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    snap1, st1 = chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[0], 3.0))
    assert st1 == BarStatus.ACCEPTED and snap1 is not None
    # Skip 3 bars (e.g., trading halt / sparse symbol)
    snap2, st2 = chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[4], 3.4))
    assert st2 == BarStatus.ACCEPTED and snap2 is not None
    assert snap2.sma["ma2"].ready
    assert abs(snap2.sma["ma2"].value - 3.2) < 1e-9


def test_nan_inf_input_does_not_poison_stream_handle():
    """P1 regression: NaN/Inf close must report ready=False for that turn and not
    permanently poison EMA/MACD C handles."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=5)
    h.bind_ema("e3", 3)
    h.bind_macd("m", fast=3, slow=5, signal=2)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    for i in range(8):
        snap, st = chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[i], 10.0 + i * 0.1))
        assert st == BarStatus.ACCEPTED
    assert snap is not None and snap.all_ready

    # Feed a bar with NaN close
    bad_snap, st_bad = chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[8], float("nan")))
    assert st_bad == BarStatus.ACCEPTED
    assert bad_snap is not None
    assert not bad_snap.ema["e3"].ready
    assert not bad_snap.macd["m"].ready
    assert not bad_snap.all_ready

    # Next finite bar must recover cleanly without NaN poisoning
    rec_snap, st_rec = chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[9], 10.9))
    assert st_rec == BarStatus.ACCEPTED
    assert rec_snap is not None
    assert rec_snap.ema["e3"].ready and math.isfinite(rec_snap.ema["e3"].value)
    assert rec_snap.macd["m"].ready and math.isfinite(rec_snap.macd["m"].dif)


def test_qfq_anchor_rescale_resets_and_rewarms_cleanly():
    """P1 regression: QFQ ('-') ex-dividend rescale should re-warmup instead of BarConflictError."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res)
    h = chain.register_series("SSE.ETF.510300-", "m5", warmup_bars=5)
    h.bind_sma("ma3", 3)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    for i in range(4):
        chain.on_bar("SSE.ETF.510300-", "m5", _make_bar(labels[i], 4.0))

    # Next bar arrives after QFQ factor rescale (all history scaled by 0.5)
    rescaled = [_make_bar(labels[i], 2.0) for i in range(5)]

    def get_bars(_code: str, _period: str, count: int, _is_main: bool):
        return rescaled[-count:]

    ok, view = chain.sync_before_calculate(labels[4] // 10000, labels[4] % 10000, get_bars)
    assert ok
    assert abs(view[h.key].sma["ma3"].value - 2.0) < 1e-9


def test_warmup_rejects_gapped_history_and_binding_lower_bounds():
    """P1/P2 regression: warmup checks continuity when allow_sparse_bars=False;
    SMA/EMA/MACD reject period < 2."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=5)
    with pytest.raises(ValueError):
        h.bind_sma("bad_sma", 1)
    with pytest.raises(ValueError):
        h.bind_ema("bad_ema", 1)
    with pytest.raises(ValueError):
        h.bind_macd("bad_macd", fast=1, slow=5, signal=2)
    h.bind_sma("ma2", 2)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    gapped = [_make_bar(labels[0], 3.0), _make_bar(labels[2], 3.2)]
    snap, ok = chain.warmup(h.key, gapped)
    assert not ok and snap is None


def test_online_aux_series_prepares_bars_and_clears_cache(monkeypatch):
    """P1 regression: online mode must call stra_prepare_bars for aux series and clear
    bar cache before internal backfill reads."""
    _install_mock_wtpy(monkeypatch)

    prepared: list[tuple[str, str, int, bool]] = []
    subbed: list[tuple[str, str]] = []
    bars_calls: list[tuple[str, str, int, bool]] = []

    class _FakeOnlineCtx:
        def __init__(self):
            self.__bar_cache__ = {"SSE.ETF.510300#m5": "stale"}

        def stra_prepare_bars(self, code, period, count, isMain=False):
            prepared.append((code, period, count, isMain))

        def stra_sub_bar_events(self, code, period):
            subbed.append((code, period))

        def stra_get_bars(self, code, period, count, isMain=False):
            bars_calls.append((code, period, count, isMain))
            # Cache must have been cleared before calling stra_get_bars
            assert not self.__bar_cache__
            return []

    class _OnlineAuxStrat:
        def __init__(self, name: str):
            self._name = name

        def name(self) -> str:
            return self._name

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=20, is_main=False)

    raw = _FakeOnlineCtx()
    adapter = build_managed_cta_adapter(
        _OnlineAuxStrat("online_aux_test"),
        mode="online",
    )
    adapter.on_init(raw)
    assert ("SSE.ETF.510300", "m5", 20, False) in prepared
    assert ("SSE.ETF.510300", "m5") in subbed
    adapter._internal_get_bars(raw, "SSE.ETF.510300", "m5", 20, False)
    assert len(bars_calls) == 1


def test_parse_holidays_nested_market_data_dict_format():
    """P0 regression: real market_data.py calendar uses nested dict under calendar_weekday_closures."""
    real_cal = {
        "version": 1,
        "calendar_coverage": {"SH": [20240101, 20241231], "SZ": [20240101, 20241231]},
        "calendar_weekday_closures": {"SH": [20240101, 20240501], "SZ": [20240101, 20240501]},
    }
    res = SessionCloseResolver(calendar=real_cal)
    assert not res._is_trading_day(20240101)
    assert not res._is_trading_day(20240501)
    assert res._is_trading_day(20240102)
    assert res.prev_trading_day(20240102) == 20231229
    assert res.next_trading_day(20240430) == 20240502


def test_outage_gap_exceeding_max_backfill_bars_resets_and_recovers():
    """P1 regression: outage gap > max_backfill_bars (not anchor_covered) must cleanly reset & rewarm."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res, max_backfill_bars=16)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=10, is_main=True)
    h.bind_sma("ma5", 5).bind_ema("ema5", 5)

    # Full day has 48 m5 bars; warm up bars 0..5, then jump to bar 35 (gap = 30 > max_backfill_bars=16).
    labels = res.close_labels_for_trading_day(20240102, "m5")
    all_bars = [_make_bar(lbl, 3.5 + i * 0.01) for i, lbl in enumerate(labels)]
    snap_init, ok_init = chain.warmup(h.key, all_bars[:6])
    assert ok_init and snap_init is not None and snap_init.close_time == labels[5]

    target_idx = 35
    cur_date = labels[target_idx] // 10000
    cur_time = labels[target_idx] % 10000

    # Backfill returns only the latest 16 bars (bars 20..35), which does NOT cover anchor bar 5.
    tail = all_bars[target_idx - 15 : target_idx + 1]
    assert tail[0]["date"] * 10000 + (tail[0]["time"] % 10000) > labels[5]

    ok, view = chain.sync_before_calculate(cur_date, cur_time, lambda *_: tail)
    assert ok
    snap = view[h.key]
    assert snap.aligned and snap.all_ready
    assert snap.close_time == labels[target_idx]
    arr_tail = np.asarray([b["close"] for b in tail], dtype=np.float64)
    assert abs(snap.sma["ma5"].value - float(talib.SMA(arr_tail, 5)[-1])) <= 1e-12
    assert abs(snap.ema["ema5"].value - float(talib.EMA(arr_tail, 5)[-1])) <= 1e-12
    assert chain.stats.backfill_hits == 1
    assert chain.stats.backfill_bars_replayed == len(tail)


def test_qfq_normal_gapless_next_day_ex_dividend_rescale_no_scale_mixing(monkeypatch):
    """P1 regression: gapless next-day QFQ ex-dividend open must check anchor before committing."""
    _install_mock_wtpy(monkeypatch)
    res = SessionCloseResolver(trading_days=[20240102, 20240103])
    chain = IndicatorChain(resolver=res)
    h = chain.register_series("SSE.ETF.510300-", "m5", warmup_bars=10, is_main=True)
    h.bind_sma("ma5", 5).bind_ema("ema5", 5)

    day1_labels = res.close_labels_for_trading_day(20240102, "m5")[-6:]
    day2_open = res.close_labels_for_trading_day(20240103, "m5")[0]  # 202401030935

    # Day 1 old scale: closes around 4.00
    day1_old_closes = (4.00, 4.02, 4.04, 4.06, 4.08, 4.10)
    day1_old_bars = [_make_bar(lbl, px) for lbl, px in zip(day1_labels, day1_old_closes)]
    snap1, ok1 = chain.warmup(h.key, day1_old_bars)
    assert ok1 and snap1 is not None and snap1.close_time == day1_labels[-1]
    old_ema = snap1.ema["ema5"].value

    # Session transition + normal gapless 09:35 bar arriving via on_bar on ex-dividend day (0.5x scale).
    chain.mark_session_begin()
    day2_bar = _make_bar(day2_open, 2.06)
    snap_after_bar, st_bar = chain.on_bar("SSE.ETF.510300-", "m5", day2_bar)
    assert st_bar == BarStatus.STAGED_GAP
    # Must NOT have committed/mixed new scale into old EMA yet!
    assert snap_after_bar is not None and snap_after_bar.ema["ema5"].value == old_ema

    # Backfill returns rescaled history (day 1 * 0.5 + day 2 open).
    rescaled_closes = tuple(px * 0.5 for px in day1_old_closes) + (2.06,)
    rescaled_bars = [
        _make_bar(lbl, px) for lbl, px in zip((*day1_labels, day2_open), rescaled_closes)
    ]
    ok2, view2 = chain.sync_before_calculate(20240103, 935, lambda *_: rescaled_bars)
    assert ok2
    snap2 = view2[h.key]
    assert snap2.aligned and snap2.all_ready and snap2.close_time == day2_open
    arr = np.asarray(rescaled_closes, dtype=np.float64)
    assert abs(snap2.sma["ma5"].value - float(talib.SMA(arr, 5)[-1])) <= 1e-12
    assert abs(snap2.ema["ema5"].value - float(talib.EMA(arr, 5)[-1])) <= 1e-12


def test_bind_talib_strict_validation_edge_cases():
    """P1 regression: SMA(timeperiod=1), BBANDS(matype=999), NaN float param, single-sided fastperiod=30."""
    from talib import abstract

    chain = IndicatorChain()
    h = chain.register_series("SSE.ETF.510300", "d1", warmup_bars=40)

    # lookback < 0 rejected instead of clamped to 1
    with pytest.raises(ValueError, match="lookback"):
        h.bind_talib("bb_bad", "BBANDS", matype=999)
    # non-finite float param rejected
    with pytest.raises(ValueError, match="non-finite"):
        h.bind_talib("bb_nan", "BBANDS", nbdevup=float("nan"))
    with pytest.raises(ValueError, match="non-finite"):
        h.bind_talib("bb_inf", "BBANDS", nbdevdn=float("inf"))
    # single-sided fastperiod=30 vs default slowperiod=26 rejected
    with pytest.raises(ValueError, match="fastperiod"):
        h.bind_talib("macd_single_bad", "MACD", fastperiod=30)

    # SMA(timeperiod=1): if TA-Lib reports lookback < 0, reject; if >= 0 (TA-Lib 0.8.4),
    # bind cleanly with min_bars == lookback + 1 and match batch talib.SMA on bar 1.
    afn_sma1 = abstract.Function("SMA")
    afn_sma1.set_parameters({"timeperiod": 1})
    if int(afn_sma1.lookback) < 0:
        with pytest.raises(ValueError, match="lookback"):
            h.bind_talib("sma1", "SMA", timeperiod=1)
    else:
        h.bind_talib("sma1", "SMA", timeperiod=1)
        snap, st = chain.on_bar("SSE.ETF.510300", "d1", _mk_bar(20240102, 0, 3.512))
        assert st == BarStatus.ACCEPTED and snap is not None
        assert snap.values["sma1"].ready
        assert abs(snap.values["sma1"].value - 3.512) <= 1e-12


def test_adapter_forced_session_close_bar_not_future_rejected_and_freeze_error_captured(monkeypatch):
    """P2 regressions: forced 15:00 close when cur_time < 1500 is accepted; freeze error captured."""
    _install_mock_wtpy(monkeypatch)

    class _Strat:
        def name(self):
            return "forced_close"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=10).bind_sma("ma", 2)

    class _Ctx:
        def stra_get_date(self):
            return 20240102

        def stra_get_time(self):
            return 1459

        def stra_get_bars(self, *a):
            return []

    ad = build_managed_cta_adapter(_Strat(), mode="backtest")
    raw = _Ctx()
    ad.on_init(raw)
    ad.on_bar(raw, "SSE.ETF.510300", "m5", _mk_bar(20240102, 1455, 3.58))
    ad.on_bar(raw, "SSE.ETF.510300", "m5", _mk_bar(20240102, 1500, 3.60))
    snap = ad._indicators.snapshot("SSE.ETF.510300", "m5")
    assert snap is not None and snap.close_time == 202401021500
    assert ad._indicators.stats.future_rejected == 0

    # Verify warmup buffer is cleared once handle opens
    slot = ad._indicators._series[SeriesKey.make("SSE.ETF.510300", "m5")].slots["ma"]
    assert slot._handle is not None
    assert all(len(b) == 0 for b in slot._bufs)

    # Verify backtest on_init captures exception from freeze()
    class _BadFreezeStrat:
        def name(self):
            return "bad_freeze"

        def on_init(self, ctx):
            ctx.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=10).bind_sma("ma", 2)
            ctx.indicators.freeze = lambda: (_ for _ in ()).throw(RuntimeError("boom_freeze"))

    ad2 = build_managed_cta_adapter(_BadFreezeStrat(), mode="backtest")
    ad2.on_init(raw)
    assert isinstance(ad2.captured_error, RuntimeError)
    assert "boom_freeze" in str(ad2.captured_error)


def test_permanent_single_bar_hole_inside_window_recovers_after_min_bars():
    """R3 regression: a permanent 1-bar hole inside max_backfill_bars must recover
    as soon as max_min contiguous bars arrive after the hole, instead of stalling 512 bars."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res, max_backfill_bars=512)
    h = chain.register_series("SSE.ETF.510300", "m5", warmup_bars=10)
    h.bind_sma("ma3", 3)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    # Warm up bars 0..4
    for i in range(5):
        chain.on_bar("SSE.ETF.510300", "m5", _make_bar(labels[i], 3.0 + i * 0.1))

    # Bar 5 is permanently missing in authoritative history!
    # History contains 0..4 and 6..10 (missing index 5).
    his = [_make_bar(labels[i], 3.0 + i * 0.1) for i in range(11) if i != 5]

    def get_bars_up_to(end_idx: int):
        cutoff = labels[end_idx]
        return lambda _c, _p, cnt, _m: [b for b in his if b["date"] * 10000 + (b["time"] % 10000) <= cutoff][-cnt:]

    # Right after the hole (idx=6, only 1 contiguous bar after hole < min_bars=3): skipped
    ok6, _ = chain.sync_before_calculate(labels[6] // 10000, labels[6] % 10000, get_bars_up_to(6))
    assert not ok6

    # idx=7 (2 contiguous bars after hole < 3): still skipped
    ok7, _ = chain.sync_before_calculate(labels[7] // 10000, labels[7] % 10000, get_bars_up_to(7))
    assert not ok7

    # idx=8 (3 contiguous bars [6,7,8] == min_bars=3): automatically resets & recovers!
    ok8, view8 = chain.sync_before_calculate(labels[8] // 10000, labels[8] % 10000, get_bars_up_to(8))
    assert ok8
    assert view8[h.key].aligned
    assert view8[h.key].close_time == labels[8]
    want_sma = (3.6 + 3.7 + 3.8) / 3.0
    assert abs(view8[h.key].sma["ma3"].value - want_sma) < 1e-12


def test_qfq_rewarmup_and_initial_warmup_with_gap_recover_via_contiguous_tail():
    """R4 regression: both initial warmup (not st.has_last) and QFQ rescale re-warmup
    must recover from the contiguous tail >= max_min when older history has a hole."""
    res = SessionCloseResolver()
    chain = IndicatorChain(resolver=res, max_backfill_bars=512)
    h = chain.register_series("SSE.ETF.510300-", "m5", warmup_bars=10)
    h.bind_sma("ma3", 3)

    labels = res.close_labels_for_trading_day(20240102, "m5")
    # History has a hole at idx=2, followed by 4 contiguous bars [3,4,5,6] (>= min_bars=3)
    his_with_hole = [_make_bar(labels[i], 2.0 + i * 0.1) for i in (0, 1, 3, 4, 5, 6)]
    ok, view = chain.sync_before_calculate(
        labels[6] // 10000, labels[6] % 10000, lambda _c, _p, _cnt, _m: his_with_hole
    )
    assert ok
    assert view[h.key].aligned
    assert view[h.key].close_time == labels[6]
    assert abs(view[h.key].sma["ma3"].value - (2.4 + 2.5 + 2.6) / 3.0) < 1e-12

    # Simulate QFQ rescale across session boundary where new rescaled window also has a hole
    chain.mark_session_begin()
    next_day_labels = res.close_labels_for_trading_day(20240103, "m5")
    # Rescaled history: anchor bar labels[6] halved (1.3 instead of 2.6), hole at next_day_labels[0],
    # followed by 3 contiguous bars [1,2,3] (>= min_bars=3).
    rescaled_with_hole = [
        _make_bar(labels[6], 1.3),
        _make_bar(next_day_labels[1], 1.5),
        _make_bar(next_day_labels[2], 1.6),
        _make_bar(next_day_labels[3], 1.7),
    ]
    ok2, view2 = chain.sync_before_calculate(
        next_day_labels[3] // 10000,
        next_day_labels[3] % 10000,
        lambda _c, _p, _cnt, _m: rescaled_with_hole,
    )
    assert ok2
    assert view2[h.key].aligned
    assert view2[h.key].close_time == next_day_labels[3]
    assert abs(view2[h.key].sma["ma3"].value - (1.5 + 1.6 + 1.7) / 3.0) < 1e-12




