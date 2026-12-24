"""Native wtpy + TA-Lib 0.8.4 stream integration tests (backtest + online).

Uses hardcoded literal prices (no round(), no PRNG) written into a single shared
immutable DSB verified by SHA-256 and known-price read-back.

Tests:
1. Native WtBtEngine(ET_CTA) backtest via build_managed_cta_adapter:
   - Multi-period (m5 main + m15 aux) + SMA/EMA/MACD.
   - Compares SessionCloseResolver bar labels against actual WT generated bar labels.
   - Verifies every-turn stream == batch (<= 1e-12) once ready.
   - Verifies session persistence across trading days (session_end does NOT reset).
   - Verifies non-empty signals.csv & trades.csv and legacy non-indicator zero-regression.
2. Native WtEngine(ET_CTA) online via libWtPorter.so + ExtParser (no live QMT):
   - Runs identical tick/bar events through observe_only=True (readonly) and local sim.
   - Verifies real native callbacks (on_init, on_bar, on_calculate), identical per-turn
     IndicatorSnapshot across readonly & sim, readonly write blocking vs sim execution.
"""
from __future__ import annotations

import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import time

import pytest

np = pytest.importorskip("numpy")
talib = pytest.importorskip("talib")

ROOT = Path(__file__).resolve().parents[3]
STRATEGIES_DIR = str(ROOT / "strategies")
if STRATEGIES_DIR not in sys.path:
    sys.path.insert(0, STRATEGIES_DIR)

wtpy = pytest.importorskip("wtpy")

from host.adapters import build_managed_cta_adapter
from host.indicators import SessionCloseResolver

# 60 independent hardcoded literal prices (zero round(), zero PRNG) spanning 2 trading days
# (30 m5 bars on 20240102 + 30 m5 bars on 20240103).
LITERAL_M5_CLOSES: tuple[float, ...] = (
    3.510, 3.522, 3.515, 3.534, 3.548, 3.539, 3.557, 3.571, 3.562, 3.584,
    3.599, 3.588, 3.606, 3.621, 3.612, 3.635, 3.649, 3.638, 3.662, 3.679,
    3.668, 3.694, 3.711, 3.698, 3.725, 3.742, 3.729, 3.758, 3.776, 3.763,
    3.789, 3.805, 3.792, 3.818, 3.836, 3.821, 3.849, 3.867, 3.854, 3.881,
    3.898, 3.876, 3.849, 3.822, 3.801, 3.784, 3.762, 3.745, 3.729, 3.751,
    3.774, 3.796, 3.819, 3.842, 3.865, 3.888, 3.911, 3.934, 3.957, 3.980,
)

SESSIONS = {
    "SD0930": {
        "name": "A-Share",
        "offset": 0,
        "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}],
    }
}
COMMODITIES = {
    "SSE": {
        "ETF": {
            "name": "ETF",
            "precision": 3,
            "pricetick": 0.001,
            "session": "SD0930",
            "trademode": 0,
            "volscale": 1,
        }
    }
}
CONTRACTS = {
    "SSE": {
        "510300": {
            "area": "",
            "code": "510300",
            "exchg": "SSE",
            "name": "510300",
            "product": "ETF",
            "rules": "",
        }
    }
}
HOLIDAYS = {"CHINA": []}
FEES = {
    "SSE.ETF": {
        "open": 0.0003,
        "close": 0.0003,
        "closetoday": 0.0003,
        "byvolume": False,
    }
}


def _build_shared_dsb(base_dir: Path) -> tuple[Path, str, list[int]]:
    """Create a single shared immutable m5 DSB from hardcoded literals and verify read-back."""
    from wtpy.WtCoreDefs import WTSBarStruct
    from wtpy.wrapper import WtDataHelper

    resolver = SessionCloseResolver(SESSIONS, trading_days=[20240102, 20240103])
    # 48 complete m5 bars on 20240102 (09:35..15:00) + 12 m5 bars on 20240103 (09:35..10:30).
    day1_slots = resolver.close_labels_for_trading_day(20240102, "m5")
    day2_slots = resolver.close_labels_for_trading_day(20240103, "m5")[:12]
    labels = day1_slots + day2_slots
    assert len(labels) == len(LITERAL_M5_CLOSES) == 60

    c_bars = (WTSBarStruct * len(labels))()
    for i, (lbl, px) in enumerate(zip(labels, LITERAL_M5_CLOSES)):
        d = lbl // 10000
        hhmm = lbl % 10000
        c_bars[i].date = 0
        c_bars[i].time = (d - 19900000) * 10000 + hhmm
        c_bars[i].open = px - 0.005
        c_bars[i].high = px + 0.010
        c_bars[i].low = px - 0.010
        c_bars[i].close = px
        c_bars[i].settle = px
        c_bars[i].vol = 10000.0
        c_bars[i].money = 10000.0 * px

    dsb_dir = base_dir / "his" / "min5" / "SSE"
    dsb_dir.mkdir(parents=True, exist_ok=True)
    dsb_path = dsb_dir / "510300.dsb"

    helper = WtDataHelper()
    ok = helper.store_bars(str(dsb_path), ctypes.pointer(c_bars[0]), len(labels), "m5")
    assert ok, "store_bars failed"
    digest = sha256(dsb_path.read_bytes()).hexdigest()

    # Known-price read-back verification.
    rb = helper.read_dsb_bars(str(dsb_path))
    assert len(rb) == 60
    assert abs(float(rb.closes[0]) - LITERAL_M5_CLOSES[0]) <= 1e-12
    assert abs(float(rb.closes[47]) - LITERAL_M5_CLOSES[47]) <= 1e-12
    assert abs(float(rb.closes[59]) - LITERAL_M5_CLOSES[59]) <= 1e-12
    assert int(rb.bartimes[0]) == labels[0]
    assert int(rb.bartimes[59]) == labels[59]
    return dsb_path, digest, labels


def _write_common_files(common: Path) -> dict[str, Path]:
    common.mkdir(parents=True, exist_ok=True)
    files = {
        "commodities": common / "commodities.json",
        "contracts": common / "contracts.json",
        "sessions": common / "sessions.json",
        "holidays": common / "holidays.json",
        "fees": common / "fees.json",
    }
    files["commodities"].write_text(json.dumps(COMMODITIES), encoding="utf-8")
    files["contracts"].write_text(json.dumps(CONTRACTS), encoding="utf-8")
    files["sessions"].write_text(json.dumps(SESSIONS), encoding="utf-8")
    files["holidays"].write_text(json.dumps(HOLIDAYS), encoding="utf-8")
    files["fees"].write_text(json.dumps(FEES), encoding="utf-8")
    return files


def _write_log_cfg(path: Path) -> Path:
    path.write_text(
        "root:\n  level: warn\n  async: false\n  sinks:\n"
        "    - type: ostream_sink\n      pattern: \"[%H:%M:%S.%e] [%l] %v\"\n"
        "      force_flush: true\n",
        encoding="utf-8",
    )
    return path


def _run_in_subprocess(fn_name: str, extra_env: dict[str, str] | None = None):
    """Run each WT native engine in its own clean Python process (WT global singletons)."""
    import subprocess

    env = dict(os.environ)
    env["WT_NATIVE_SUBPROC"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "cache_dir=/tmp/pytest_cache", "-s", "-v", __file__, "-k", fn_name],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"subprocess {fn_name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    for line in proc.stdout.splitlines():
        if "NATIVE_" in line:
            print(line, flush=True)


def test_native_backtest_multiperiod_indicators_and_legacy(tmp_path: Path):
    if os.environ.get("WT_NATIVE_SUBPROC") != "1":
        _run_in_subprocess("test_native_backtest_multiperiod_indicators_and_legacy", {"WT_BT_CASE": "ind"})
        _run_in_subprocess("test_native_backtest_multiperiod_indicators_and_legacy", {"WT_BT_CASE": "legacy"})
        return

    from wtpy import EngineType, WtBtEngine

    bt_case = os.environ.get("WT_BT_CASE", "ind")
    storage = tmp_path / "storage"
    common = tmp_path / "common"
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    dsb_path, digest_before, labels = _build_shared_dsb(storage)
    files = _write_common_files(common)
    log_cfg = _write_log_cfg(tmp_path / "logcfgbt.yaml")

    resolver = SessionCloseResolver(SESSIONS, trading_days=[20240102, 20240103])
    expected_m5_set = set(labels)
    expected_m15_labels = set(
        resolver.close_labels_for_trading_day(20240102, "m15")
        + resolver.close_labels_for_trading_day(20240103, "m15")
    )

    cfg = {
        "env": {
            "mocker": "cta",
            "mode": "product",
            "product": {"session": "SD0930"},
        },
        "replayer": {
            "mode": "storage",
            "path": str(storage),
            "basefiles": {
                "commodity": str(files["commodities"]),
                "contract": str(files["contracts"]),
                "session": str(files["sessions"]),
                "holiday": str(files["holidays"]),
            },
            "store": {"module": "WtDataStorage", "path": str(storage)},
            "fees": str(files["fees"]),
            "stime": 202401020930,
            "etime": 202401031500,
        },
    }
    cfg_file = tmp_path / "configbt.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    # Save and restore cwd
    prev_cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        if bt_case == "legacy":
            legacy_calcs = []

            class LegacyStrategy:
                def name(self):
                    return "native_legacy_cta"

                def on_init(self, ctx):
                    ctx.stra_prepare_bars("SSE.ETF.510300", "m5", 60, True)

                def on_calculate(self, ctx):
                    legacy_calcs.append(int(ctx.stra_get_date()) * 10000 + int(ctx.stra_get_time()))
                    if len(legacy_calcs) == 10:
                        ctx.stra_set_position("SSE.ETF.510300", 100, "leg_buy")

            adapter = build_managed_cta_adapter(
                LegacyStrategy(),
                mode="backtest",
                default_lot=100,
                session_config=SESSIONS,
            )
            engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(log_cfg), outDir=str(out_dir))
            engine.init(str(common), str(cfg_file))
            engine.set_cta_strategy(adapter)
            engine.run_backtest()
            adapter.raise_if_failed()
            assert adapter._indicators is None
            engine.release_backtest()
            assert len(legacy_calcs) >= 50
            assert sha256(dsb_path.read_bytes()).hexdigest() == digest_before
            print(f"NATIVE_LEGACY_PASS calcs={len(legacy_calcs)} dsb_sha256={digest_before[:16]}")
            return

        records = []
        session_ends = []
        bar_labels_seen = {"m5": [], "m15": []}
        closes_seen = []

        class IndStrategy:
            def name(self):
                return "native_ind_cta"

            def on_init(self, ctx):
                h_main = ctx.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=60, is_main=True)
                h_main.bind_sma("sma5", 5).bind_ema("ema5", 5).bind_macd("macd", 4, 8, 3)
                h_main.bind_talib("rsi5", "RSI", timeperiod=5)
                h_main.bind_talib("atr5", "ATR", timeperiod=5)
                h_main.bind_talib("boll5", "BBANDS", timeperiod=5, nbdevup=2.0, nbdevdn=2.0)
                h_main.bind_talib("stoch5", "STOCH", fastk_period=5, slowk_period=3, slowd_period=3)
                # Aux slower period (m15) with same indicator name "sma5".
                h_aux = ctx.indicators.register_series("SSE.ETF.510300", "m15", warmup_bars=30, required=False)
                h_aux.bind_sma("sma5", 3)

            def on_bar(self, ctx, code, period, new_bar):
                p = period.lower()
                if p in bar_labels_seen:
                    lbl = int(new_bar["time"]) + 199_000_000_000
                    bar_labels_seen[p].append(lbl)

            def on_session_end(self, ctx, cur_tdate):
                session_ends.append(int(cur_tdate))

            def on_calculate(self, ctx):
                snap = ctx.indicators.snapshot("SSE.ETF.510300", "m5")
                aux_snap = ctx.indicators.snapshot("SSE.ETF.510300", "m15")
                assert snap is not None
                if aux_snap is not None:
                    assert aux_snap.close_time <= snap.close_time
                closes_seen.append(snap.bar.close)
                records.append(
                    (
                        snap.close_time,
                        snap.sma["sma5"],
                        snap.ema["ema5"],
                        snap.macd["macd"],
                        snap.values["rsi5"],
                        snap.values["atr5"],
                        snap.multi["boll5"],
                        snap.multi["stoch5"],
                        snap.all_ready,
                    )
                )
                # Emit deterministic non-empty signals/trades across day1 & day2.
                if len(records) == 15:
                    ctx.stra_set_position("SSE.ETF.510300", 100, "buy1")
                elif len(records) == 35:
                    ctx.stra_set_position("SSE.ETF.510300", 0, "sell1")
                elif len(records) == 48:
                    ctx.stra_set_position("SSE.ETF.510300", 200, "buy2")

        adapter = build_managed_cta_adapter(
            IndStrategy(),
            mode="backtest",
            default_lot=100,
            session_config=SESSIONS,
        )
        engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(log_cfg), outDir=str(out_dir))
        engine.init(str(common), str(cfg_file))
        engine.set_cta_strategy(adapter)
        engine.run_backtest()
        adapter.raise_if_failed()
        engine.release_backtest()

        # Verify shared DSB remained immutable (unchanged SHA-256).
        assert sha256(dsb_path.read_bytes()).hexdigest() == digest_before

        # Verify WT bar labels match SessionCloseResolver labels (non-vacuous!).
        assert len(records) >= 50, f"expected >= 50 turns, got {len(records)}"
        assert len(bar_labels_seen["m5"]) >= 50, f"expected >= 50 m5 on_bar callbacks, got {len(bar_labels_seen['m5'])}"
        assert len(bar_labels_seen["m15"]) >= 10, f"expected >= 10 m15 on_bar callbacks, got {len(bar_labels_seen['m15'])}"
        assert set(bar_labels_seen["m5"]).issubset(expected_m5_set)
        assert all(lbl in expected_m15_labels for lbl in bar_labels_seen["m15"])
        assert len(session_ends) >= 1

        # Verify every-turn stream == batch TA-Lib <= 1e-12 against ground-truth literals!
        label_to_idx = {lbl: i for i, lbl in enumerate(labels)}
        ready_count = 0
        for ct, sma_s, ema_s, macd_s, rsi_s, atr_s, boll_s, stoch_s, _ in records:
            pos = label_to_idx[ct]
            arr = np.asarray(LITERAL_M5_CLOSES[: pos + 1], dtype=np.float64)
            highs_arr = arr + 0.010
            lows_arr = arr - 0.010
            if sma_s.ready:
                assert abs(sma_s.value - float(talib.SMA(arr, 5)[-1])) <= 1e-12
            if ema_s.ready:
                assert abs(ema_s.value - float(talib.EMA(arr, 5)[-1])) <= 1e-12
            if macd_s.ready:
                ready_count += 1
                dif_b, sig_b, hist_b = talib.MACD(arr, 4, 8, 3)
                assert abs(macd_s.dif - float(dif_b[-1])) <= 1e-12
                assert abs(macd_s.signal - float(sig_b[-1])) <= 1e-12
                assert abs(macd_s.hist - float(hist_b[-1])) <= 1e-12
            if rsi_s.ready:
                assert abs(rsi_s.value - float(talib.RSI(arr, 5)[-1])) <= 1e-12
            if atr_s.ready:
                assert abs(atr_s.value - float(talib.ATR(highs_arr, lows_arr, arr, 5)[-1])) <= 1e-12
            if boll_s.ready:
                ub, mb, lb = talib.BBANDS(arr, 5, 2.0, 2.0)
                assert abs(boll_s["upperband"] - float(ub[-1])) <= 1e-12
                assert abs(boll_s["middleband"] - float(mb[-1])) <= 1e-12
                assert abs(boll_s["lowerband"] - float(lb[-1])) <= 1e-12
            if stoch_s.ready:
                sk, sd = talib.STOCH(highs_arr, lows_arr, arr, 5, 3, 0, 3, 0)
                assert abs(stoch_s["slowk"] - float(sk[-1])) <= 1e-12
                assert abs(stoch_s["slowd"] - float(sd[-1])) <= 1e-12
        assert ready_count > 30
        assert records[-1][4].ready and records[-1][5].ready and records[-1][6].ready and records[-1][7].ready

        # Non-empty signals.csv and trades.csv.
        sig_csv = out_dir / "native_ind_cta" / "signals.csv"
        trd_csv = out_dir / "native_ind_cta" / "trades.csv"
        assert sig_csv.is_file() and len(sig_csv.read_text().strip().splitlines()) >= 4
        assert trd_csv.is_file() and len(trd_csv.read_text().strip().splitlines()) >= 3
        print(
            f"NATIVE_BT_PASS turns={len(records)} ready={ready_count} "
            f"last_sma={records[-1][1].value!r} last_ema={records[-1][2].value!r} "
            f"last_macd=({records[-1][3].dif!r},{records[-1][3].signal!r},{records[-1][3].hist!r}) "
            f"dsb_sha256={digest_before[:16]}"
        )
    finally:
        os.chdir(prev_cwd)


def test_native_online_observe_only_vs_sim_parity(tmp_path: Path):
    """Run identical ExtParser events on native WtEngine(ET_CTA) readonly vs sim."""
    mode = os.environ.get("WT_ONLINE_PARITY_MODE")
    if not mode:
        import json as _json

        from datetime import datetime, timedelta
        now_m = datetime.now().replace(second=0, microsecond=0)
        anchor_dt = now_m.replace(hour=23, minute=50) if (now_m.hour == 23 and now_m.minute >= 52) else now_m + timedelta(minutes=2)
        base_iso = anchor_dt.isoformat()
        ro_file = tmp_path / "ro.json"
        sim_file = tmp_path / "sim.json"
        _run_in_subprocess(
            "test_native_online_observe_only_vs_sim_parity",
            {"WT_ONLINE_PARITY_MODE": "readonly", "WT_ONLINE_OUT": str(ro_file), "WT_ONLINE_BASE_ISO": base_iso},
        )
        _run_in_subprocess(
            "test_native_online_observe_only_vs_sim_parity",
            {"WT_ONLINE_PARITY_MODE": "sim", "WT_ONLINE_OUT": str(sim_file), "WT_ONLINE_BASE_ISO": base_iso},
        )
        ro = _json.loads(ro_file.read_text())
        sim = _json.loads(sim_file.read_text())
        assert ro["init_called"] and sim["init_called"]
        assert ro["bars_seen"] >= 3 and sim["bars_seen"] == ro["bars_seen"]
        assert ro["calc_count"] >= 3 and sim["calc_count"] == ro["calc_count"]
        assert len(ro["snapshots"]) == len(sim["snapshots"]) and len(ro["snapshots"]) >= 3
        want_smas = (3.480, 3.525, 3.560)
        for idx, (s_ro, s_sim) in enumerate(zip(ro["snapshots"], sim["snapshots"])):
            assert s_ro["ct"] == s_sim["ct"] and s_ro["ready"] == s_sim["ready"]
            for fld in ("sma", "ema", "rsi2"):
                if s_ro[fld] is None:
                    assert s_sim[fld] is None
                else:
                    assert abs(s_ro[fld] - s_sim[fld]) <= 1e-12
            if idx < len(want_smas):
                assert abs(s_ro["sma"] - want_smas[idx]) <= 1e-12
                # Strictly rising closes (3.41..3.58) => RSI(2) == 100.0
                assert abs(s_ro["rsi2"] - 100.0) <= 1e-12
        assert ro["observe_logs"] >= 3 and ro["raw_writes"] == 0
        assert sim["raw_writes"] >= 3
        return

    from datetime import datetime, timedelta
    import struct
    from wtpy import BaseExtParser, EngineType, WtEngine
    from wtpy.WtCoreDefs import WTSBarStruct, WTSTickStruct
    from wtpy.wrapper import WtDataHelper

    online_sessions = {
        "ALLDAY": {
            "name": "ALLDAY",
            "offset": 0,
            "auction": {"from": 0, "to": 0},
            "sections": [{"from": 0, "to": 2359}],
        }
    }
    online_commodities = {
        "SSE": {
            "ETF": {
                "name": "ETF",
                "precision": 3,
                "pricetick": 0.001,
                "session": "ALLDAY",
                "trademode": 0,
                "volscale": 1,
            }
        }
    }

    common = tmp_path / "common"
    storage = tmp_path / "storage"
    (storage / "his" / "min1" / "SSE").mkdir(parents=True, exist_ok=True)
    rt_dmb = storage / "rt" / "min1" / "SSE" / "510300.dmb"
    rt_dmb.parent.mkdir(parents=True, exist_ok=True)

    # Anchor deterministic literal m1 bars near current wall clock (shared across ro/sim),
    # clamping before 23:54 to avoid crossing midnight during the 3-minute test window.
    base_iso = os.environ.get("WT_ONLINE_BASE_ISO")
    if base_iso:
        base_dt = datetime.fromisoformat(base_iso)
    else:
        now_m = datetime.now().replace(second=0, microsecond=0)
        base_dt = now_m.replace(hour=23, minute=50) if (now_m.hour == 23 and now_m.minute >= 52) else now_m + timedelta(minutes=2)
    his_prices = (3.410, 3.420, 3.430, 3.440, 3.450)
    c_his = (WTSBarStruct * len(his_prices))()
    for i, px in enumerate(his_prices):
        # End history cleanly at base_dt so base_dt+1min is contiguous (zero gap).
        dt = base_dt - timedelta(minutes=len(his_prices) - 1 - i)
        d = int(dt.strftime("%Y%m%d"))
        c_his[i].date = 0
        c_his[i].time = (d - 19900000) * 10000 + dt.hour * 100 + dt.minute
        c_his[i].open = px
        c_his[i].high = px
        c_his[i].low = px
        c_his[i].close = px
        c_his[i].settle = px
        c_his[i].vol = 1000.0
        c_his[i].money = 1000.0 * px
    assert WtDataHelper().store_bars(
        str(storage / "his" / "min1" / "SSE" / "510300.dsb"),
        ctypes.pointer(c_his[0]),
        len(his_prices),
        "m1",
    )

    def _write_rt_dmb(rt_bars: list[tuple[datetime, float]], cap: int = 16) -> None:
        tdate = int(base_dt.strftime("%Y%m%d"))
        hdr = b"&^%$#@!\x00" + struct.pack("<HHIII", 1, 3, len(rt_bars), cap, tdate)
        buf = bytearray(hdr)
        for dt, px in rt_bars:
            b = WTSBarStruct()
            d = int(dt.strftime("%Y%m%d"))
            b.date = 0
            b.time = (d - 19900000) * 10000 + dt.hour * 100 + dt.minute
            b.open = px
            b.high = px
            b.low = px
            b.close = px
            b.settle = px
            b.vol = 100.0
            b.money = 100.0 * px
            buf.extend(bytes(b))
        # Pad remaining capacity slots with zeroed WTSBarStruct records.
        bar_sz = ctypes.sizeof(WTSBarStruct)
        if len(rt_bars) < cap:
            buf.extend(b"\x00" * (bar_sz * (cap - len(rt_bars))))
        if not rt_dmb.exists():
            rt_dmb.write_bytes(bytes(buf))
        else:
            # Write in-place so WtDataReader's existing mmap observes new bars immediately.
            with rt_dmb.open("r+b") as fh:
                fh.seek(0)
                fh.write(bytes(buf))
                fh.flush()

    _write_rt_dmb([])

    files = _write_common_files(common)
    files["sessions"].write_text(json.dumps(online_sessions), encoding="utf-8")
    files["commodities"].write_text(json.dumps(online_commodities), encoding="utf-8")
    log_cfg = _write_log_cfg(tmp_path / "logcfg.yaml")
    act_cfg = tmp_path / "actpolicy.yaml"
    act_cfg.write_text("default:\n  order:\n    - action: open\n      limit: 0\n", encoding="utf-8")

    cfg = {
        "basefiles": {
            "commodity": str(files["commodities"]),
            "contract": str(files["contracts"]),
            "session": str(files["sessions"]),
            "holiday": str(files["holidays"]),
        },
        "data": {"store": {"module": "WtDataStorage", "path": str(storage)}},
        "env": {
            "name": "cta",
            "mode": "product",
            "product": {"session": "ALLDAY"},
            "fees": str(files["fees"]),
            "riskmon": {"active": False},
        },
        "parsers": [],
        "executers": [],
        "bspolicy": str(act_cfg),
    }
    cfg_file = tmp_path / "wt.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    observe_only = (mode == "readonly")
    out = {
        "mode": mode,
        "init_called": False,
        "bars_seen": 0,
        "calc_count": 0,
        "snapshots": [],
        "observe_logs": 0,
        "raw_writes": 0,
    }

    class FeedParser(BaseExtParser):
        def __init__(self, pid: str):
            super().__init__(pid)

    class OnlineIndStrategy:
        def __init__(self):
            self._spy_installed = False

        def name(self):
            return f"online_ind_{mode}"

        def on_init(self, ctx):
            out["init_called"] = True
            h = ctx.indicators.register_series("SSE.ETF.510300", "m1", warmup_bars=10, is_main=True)
            h.bind_sma("sma2", 2).bind_ema("ema2", 2).bind_talib("rsi2", "RSI", timeperiod=2)
            ctx.stra_sub_ticks("SSE.ETF.510300")

        def on_bar(self, ctx, code, period, new_bar):
            out["bars_seen"] += 1

        def on_calculate(self, ctx):
            out["calc_count"] += 1
            snap = ctx.indicators.snapshot("SSE.ETF.510300", "m1")
            if snap is not None:
                out["snapshots"].append({
                    "ct": int(snap.close_time),
                    "ready": bool(snap.all_ready),
                    "sma": None if not snap.sma["sma2"].ready else float(snap.sma["sma2"].value),
                    "ema": None if not snap.ema["ema2"].ready else float(snap.ema["ema2"].value),
                    "rsi2": None if not snap.values["rsi2"].ready else float(snap.values["rsi2"].value),
                })
            # Wrap once per instance to observe whether raw write reaches WT context.
            if not self._spy_installed:
                self._spy_installed = True
                orig_set = ctx._raw.stra_set_position
                orig_log = ctx._raw.stra_log_text

                def _spy_set(code, qty, tag="", lp=0.0, sp=0.0):
                    out["raw_writes"] += 1
                    return orig_set(code, qty, tag, lp, sp)

                def _spy_log(msg):
                    if "[observe_only]" in str(msg):
                        out["observe_logs"] += 1
                    return orig_log(msg)

                ctx._raw.stra_set_position = _spy_set
                ctx._raw.stra_log_text = _spy_log
            ctx.stra_set_position("SSE.ETF.510300", 100, "sim_entry")

    prev_cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        adapter = build_managed_cta_adapter(
            OnlineIndStrategy(),
            mode="online",
            observe_only=observe_only,
            allow_write_fn=lambda: not observe_only,
            default_lot=100,
            session_config=online_sessions,
        )
        engine = WtEngine(EngineType.ET_CTA, logCfg=str(log_cfg), genDir=str(tmp_path / "gen"))
        engine.init(folder=str(common), cfgfile=str(cfg_file))
        engine.commitConfig()
        engine.add_exetended_parser(FeedParser("p_ind"))
        engine.add_cta_strategy(adapter)
        engine.run(bAsync=True)
        time.sleep(0.05)

        # Append each closed literal minute bar to rt/min1/SSE/510300.dmb right before
        # pushing the next minute's ExtParser tick that closes the bar in WtCtaRtTicker.
        rt_bars_spec = [
            (base_dt, 3.510),
            (base_dt + timedelta(minutes=1), 3.540),
            (base_dt + timedelta(minutes=2), 3.580),
        ]
        pushed_rt: list[tuple[datetime, float]] = []

        def _push_tick(dt: datetime, sec: int, px: float) -> None:
            d = int(dt.strftime("%Y%m%d"))
            tm = dt.hour * 10000000 + dt.minute * 100000 + sec * 1000
            tk = WTSTickStruct()
            tk.exchg = b"SSE"
            tk.code = b"510300"
            tk.price = px
            tk.open = px
            tk.high = px
            tk.low = px
            tk.volume = 100
            tk.total_volume = 100
            tk.trading_date = d
            tk.action_date = d
            tk.action_time = tm
            engine.push_quote_from_extended_parser("p_ind", ctypes.byref(tk), 1)
            time.sleep(0.05)

        for idx, (bar_dt, bar_px) in enumerate(rt_bars_spec):
            _push_tick(bar_dt, 10, bar_px - 0.005)
            _push_tick(bar_dt, 40, bar_px)
            # Match WtCtaRtTicker's "Minute Bar ... Closed by data" close label (bar_dt + 1min).
            pushed_rt.append((bar_dt + timedelta(minutes=1), bar_px))
            _write_rt_dmb(pushed_rt)
        # Trigger final minute close.
        _push_tick(base_dt + timedelta(minutes=3), 10, 3.620)
        time.sleep(0.3)
        Path(os.environ["WT_ONLINE_OUT"]).write_text(json.dumps(out), encoding="utf-8")
        print(f"NATIVE_ONLINE_{mode.upper()}={json.dumps(out)}", flush=True)
        adapter.close_indicators()
        engine.release()
        os._exit(0)
    finally:
        os.chdir(prev_cwd)


def test_native_session_labels_align_by_section_and_overnight(tmp_path: Path):
    """Compare SessionCloseResolver close labels directly against native WT resampling."""
    if os.environ.get("WT_NATIVE_SUBPROC") != "1":
        _run_in_subprocess("test_native_session_labels_align_by_section_and_overnight")
        return

    from wtpy.WtCoreDefs import WTSBarStruct
    from wtpy.wrapper import WtDataHelper

    from types import SimpleNamespace

    helper = WtDataHelper()
    fn_sessions = {
        "SD0930": {
            **SESSIONS["SD0930"],
            "auction": {"from": 929, "to": 930},
        },
        "FN0100": {
            "name": "FuturesNight",
            "offset": 300,
            "auction": {"from": 2059, "to": 2100},
            "sections": [
                {"from": 2100, "to": 100},
                {"from": 900, "to": 1015},
                {"from": 1030, "to": 1130},
                {"from": 1330, "to": 1500},
            ],
        },
    }

    def _store_m1(path: Path, labels: list[int]) -> Path:
        c_bars = (WTSBarStruct * len(labels))()
        for i, lbl in enumerate(labels):
            d = lbl // 10000
            hhmm = lbl % 10000
            c_bars[i].date = 0
            c_bars[i].time = (d - 19900000) * 10000 + hhmm
            px = 3.5 + i * 0.001
            c_bars[i].open = px
            c_bars[i].high = px
            c_bars[i].low = px
            c_bars[i].close = px
            c_bars[i].vol = 10.0
        path.parent.mkdir(parents=True, exist_ok=True)
        assert helper.store_bars(str(path), ctypes.pointer(c_bars[0]), len(labels), "m1")
        return path

    # 1) SD0930 non-dividing m45 crossing lunch break: default align_by_section=False vs True.
    r_def = SessionCloseResolver(fn_sessions, trading_days=[20240105, 20240108])
    m1_sd = r_def.close_labels_for_trading_day(20240108, "m1", "SD0930")
    dsb_sd = _store_m1(tmp_path / "sd_m1.dsb", m1_sd)
    sd_obj = SimpleNamespace(toString=lambda: json.dumps(fn_sessions["SD0930"]))

    wt_m45_def = helper.resample_bars(str(dsb_sd), "m1", 45, 202401080930, 202401081500, sd_obj, False)
    got_def = [int(t) for t in wt_m45_def.bartimes]
    want_def = r_def.close_labels_for_trading_day(20240108, "m45", "SD0930")
    print(f"NATIVE_M45_DEFAULT got={got_def} want={want_def}")
    assert got_def == want_def

    r_sec = SessionCloseResolver(fn_sessions, trading_days=[20240105, 20240108], align_by_section=True)
    wt_m45_sec = helper.resample_bars(str(dsb_sd), "m1", 45, 202401080930, 202401081500, sd_obj, True)
    got_sec = [int(t) for t in wt_m45_sec.bartimes]
    want_sec = r_sec.close_labels_for_trading_day(20240108, "m45", "SD0930")
    print(f"NATIVE_M45_ALIGN_SEC got={got_sec} want={want_sec}")
    assert got_sec == want_sec

    # 2) Overnight FN0100 (offset=300, Fri 20240105 21:00 -> Sat 20240106 01:00 -> Mon 20240108 15:00).
    m1_fn = r_def.close_labels_for_trading_day(20240108, "m1", "FN0100")
    dsb_fn = _store_m1(tmp_path / "fn_m1.dsb", m1_fn)
    fn_obj = SimpleNamespace(toString=lambda: json.dumps(fn_sessions["FN0100"]))
    wt_fn_m15 = helper.resample_bars(str(dsb_fn), "m1", 15, 202401052100, 202401081500, fn_obj, False)
    got_fn = [int(t) for t in wt_fn_m15.bartimes]
    want_fn = r_def.close_labels_for_trading_day(20240108, "m15", "FN0100")
    print(f"NATIVE_FN0100_M15 len_got={len(got_fn)} len_want={len(want_fn)} first={got_fn[:3]} last={got_fn[-3:]}")
    assert got_fn == want_fn
