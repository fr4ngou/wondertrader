"""Integration tests for the Python Screener Framework."""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from strategies import screener
from strategies.host.adapters import GuardedCtaContext
from strategies.screener import (
    BarContext,
    Pick,
    extract_bars,
    fetch_bars,
    format_code,
    get,
    list_screeners,
    register,
    run,
    run_pipeline,
)
from strategies.wtdtservo import MemoryBarContext, WtDtServoContext, load_universe


def _make_bars(
    closes: list[float],
    *,
    start_date: int = 20261201,
    volume: float = 1000.0,
    money: float = 2e8,
    bullish_last: bool = True,
) -> list[dict]:
    bars = []
    for i, c in enumerate(closes):
        o = c * 0.99 if (i < len(closes) - 1 or bullish_last) else c * 1.01
        h = max(o, c) * 1.005
        l = min(o, c) * 0.995
        bars.append(
            {
                "date": start_date + i,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": volume,
                "money": money,
            }
        )
    return bars


class _FakeDtype:
    def __init__(self, names: tuple[str, ...]):
        self.names = names


class _FakeStructuredArray:
    def __init__(self, rows: list[dict], names: tuple[str, ...]):
        self._rows = rows
        self.dtype = _FakeDtype(names)

    def __iter__(self):
        return iter(self._rows)


class _FakeNdarraySlice:
    def __init__(self, rows: list[dict], names: tuple[str, ...]):
        self.ndarray = _FakeStructuredArray(rows, names)


class _FakeColumnarSlice:
    def __init__(self, opens, highs, lows, closes, volumes, *, bartimes=None, money=None, turnovers=None):
        self.opens = opens
        self.highs = highs
        self.lows = lows
        self.closes = closes
        self.volumes = volumes
        if bartimes is not None:
            self.bartimes = bartimes
        if money is not None:
            self.money = money
        if turnovers is not None:
            self.turnovers = turnovers


class _FakeDataFrame:
    def __init__(self, records: list[dict]):
        self._records = records

    def to_dict(self, orient: str = "dict"):
        assert orient == "records"
        return list(self._records)


class _MockCtaContext:
    def __init__(self, bars: dict[str, list[dict]], date: int = 20261225):
        self._bars = bars
        self._date = date
        self.calls: list[tuple] = []

    def stra_get_bars(self, stdCode: str, period: str, count: int, isMain: bool = False):
        self.calls.append((stdCode, period, count, isMain))
        data = self._bars.get(stdCode) or self._bars.get(stdCode.rstrip("+-"))
        if data is None:
            return None
        return data[-count:] if isinstance(data, list) else data

    def stra_get_date(self) -> int:
        return self._date


class _MockSelContext:
    def __init__(self, bars: dict[str, list[dict]], date: int = 20261225):
        self._bars = bars
        self._date = date

    def stra_get_bars(self, stdCode: str, period: str, count: int):
        data = self._bars.get(stdCode) or self._bars.get(stdCode.rstrip("+-"))
        if data is None:
            return None
        return data[-count:] if isinstance(data, list) else data

    def stra_get_date(self) -> int:
        return self._date


class _MockHftContext:
    def __init__(self, bars: dict[str, list[dict]], date: int = 20261225):
        self._bars = bars
        self._date = date

    def stra_get_bars(self, stdCode: str, period: str, count: int):
        data = self._bars.get(stdCode) or self._bars.get(stdCode.rstrip("+-"))
        if data is None:
            return None
        return data[-count:] if isinstance(data, list) else data

    def stra_get_date(self) -> int:
        return self._date


def test_no_forbidden_top_level_imports():
    strategies_dir = Path(__file__).resolve().parents[2] / "strategies"
    files = [
        *sorted((strategies_dir / "screener").glob("*.py")),
        strategies_dir / "wtdtservo.py",
        strategies_dir / "stdcode.py",
    ]
    forbidden = {"numpy", "pandas", "wtpy"}
    for py_file in files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{py_file} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, f"{py_file} imports from {node.module}"


def test_format_code():
    assert format_code("SSE.STK.600519", "hfq") == "SSE.STK.600519+"
    assert format_code("SSE.STK.600519+", "hfq") == "SSE.STK.600519+"
    assert format_code("SSE.STK.600519-", "hfq") == "SSE.STK.600519+"
    assert format_code("SSE.STK.600519+", "qfq") == "SSE.STK.600519-"
    assert format_code("SSE.STK.600519+-", "none") == "SSE.STK.600519"
    assert format_code("  SZSE.STK.000001  ", "HFQ") == "SZSE.STK.000001+"

    with pytest.raises(ValueError):
        format_code("", "hfq")
    with pytest.raises(ValueError):
        format_code("+-", "hfq")
    with pytest.raises(ValueError):
        format_code("SSE.STK.600519", "bad")
    with pytest.raises(ValueError):
        format_code("SSE.STK.600519", "")


def test_extract_bars_all_formats_and_nonfinite_filter():
    assert extract_bars(None) == []
    assert extract_bars(SimpleNamespace(ndarray=None)) == []

    # 1. ndarray with vol/money
    nd1 = _FakeNdarraySlice(
        [
            {"date": 20261201, "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5, "vol": 100.0, "money": 1050.0},
            {"date": 20261202, "open": math.nan, "high": 11.0, "low": 9.5, "close": 10.5, "vol": 100.0, "money": 1050.0},
        ],
        ("date", "open", "high", "low", "close", "vol", "money"),
    )
    out1 = extract_bars(nd1)
    assert len(out1) == 1
    assert out1[0] == {
        "date": 20261201,
        "open": 10.0,
        "high": 11.0,
        "low": 9.5,
        "close": 10.5,
        "volume": 100.0,
        "money": 1050.0,
    }

    # 2. ndarray with volume/turnover (WtNpKline schema)
    nd2 = _FakeNdarraySlice(
        [
            {"date": 20261203, "open": 12.0, "high": 13.0, "low": 11.0, "close": 12.5, "volume": 500.0, "turnover": 6250.0},
            {"date": 20261204, "open": 12.0, "high": math.inf, "low": 11.0, "close": 12.5, "volume": 500.0, "turnover": 6250.0},
        ],
        ("date", "open", "high", "low", "close", "volume", "turnover"),
    )
    out2 = extract_bars(nd2)
    assert len(out2) == 1
    assert out2[0]["volume"] == 500.0
    assert out2[0]["money"] == 6250.0

    # 3. columnar WTSTSSlice with bartimes and turnovers
    col = _FakeColumnarSlice(
        opens=[10.0, 11.0],
        highs=[12.0, 13.0],
        lows=[9.0, 10.0],
        closes=[11.0, -math.inf],
        volumes=[200.0, 300.0],
        bartimes=[20261205, 20261206],
        turnovers=[2200.0, 3300.0],
    )
    out3 = extract_bars(col)
    assert len(out3) == 1
    assert out3[0]["date"] == 20261205
    assert out3[0]["money"] == 2200.0

    # 3b. columnar WTSTSSlice with money and no bartimes
    col_money = _FakeColumnarSlice(
        opens=[10.0],
        highs=[12.0],
        lows=[9.0],
        closes=[11.0],
        volumes=[200.0],
        money=[9999.0],
    )
    out3b = extract_bars(col_money)
    assert out3b[0]["date"] == 0
    assert out3b[0]["money"] == 9999.0

    # 4. DataFrame duck-typing
    df = _FakeDataFrame(
        [
            {"date": 20261207, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.8, "vol": 400.0, "money": 4300.0},
            {"date": 20261208, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.8, "vol": math.nan, "money": 4300.0},
        ]
    )
    out4 = extract_bars(df)
    assert len(out4) == 1
    assert out4[0]["volume"] == 400.0

    # 5. Sequence[dict]
    seq = [
        {"date": 20261209, "open": 20.0, "high": 21.0, "low": 19.0, "close": 20.5, "volume": 50.0, "money": 1025.0},
        {"date": 20261210, "open": 20.0, "high": 21.0, "low": 19.0, "close": 20.5, "volume": 50.0, "money": math.inf},
    ]
    out5 = extract_bars(seq)
    assert len(out5) == 1
    assert out5[0]["date"] == 20261209


def test_context_compatibility_cta_sel_hft_guarded_dtservo_memory():
    bars = _make_bars([10.0, 10.0, 10.0, 10.0, 12.0], start_date=20261221, money=5e8)
    data = {"SSE.STK.600001+": bars}

    cta = _MockCtaContext(data, date=20261225)
    sel = _MockSelContext(data, date=20261225)
    hft = _MockHftContext(data, date=20261225)

    # GuardedCtaContext wrapping real _MockCtaContext
    fake_adapter = SimpleNamespace(
        _allocation=None,
        _order_port=None,
        _handle_get_bars=lambda raw, std_code, period, count, is_main: raw.stra_get_bars(
            std_code, period, count, is_main
        ),
    )
    guarded = GuardedCtaContext(fake_adapter, cta)

    # Fake WtDtServo
    servo_calls = []

    class _FakeServo:
        def get_bars(self, stdCode, period, fromTime=None, dataCount=None, endTime=0):
            servo_calls.append((stdCode, period, fromTime, dataCount, endTime))
            return data.get(stdCode)[-dataCount:]

        def clear_cache(self):
            servo_calls.append(("clear_cache",))

    dt_ctx = WtDtServoContext(servo=_FakeServo(), trade_date=20261225, end_time=20261225)
    mem_ctx = MemoryBarContext({"SSE.STK.600001": bars}, trade_date=20261225)

    for ctx in (cta, sel, hft, dt_ctx, mem_ctx):
        assert isinstance(ctx, BarContext)
    for ctx in (cta, sel, hft, guarded, dt_ctx, mem_ctx):
        assert callable(ctx.stra_get_bars) and callable(ctx.stra_get_date)
        picks = run("turtle_trade", ctx, ["SSE.STK.600001"], params={"window": 3, "min_turnover": 1e8})
        assert len(picks) == 1
        assert picks[0].code == "SSE.STK.600001"

    assert servo_calls == [("SSE.STK.600001+", "d1", None, 4, 20261225)]
    dt_ctx.clear_cache()
    assert servo_calls[-1] == ("clear_cache",)


def test_exclude_current_day():
    # 20261225 is unclosed today bar with giant breakout; prior bar does not break out
    bars = [
        {"date": 20261221, "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.0, "volume": 100, "money": 2e8},
        {"date": 20261222, "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 100, "money": 2e8},
        {"date": 20261223, "open": 10.1, "high": 10.6, "low": 9.9, "close": 10.1, "volume": 100, "money": 2e8},
        {"date": 20261224, "open": 10.0, "high": 10.4, "low": 9.8, "close": 10.3, "volume": 100, "money": 2e8},
        {"date": 20261225, "open": 10.3, "high": 12.0, "low": 10.2, "close": 11.9, "volume": 500, "money": 5e8},
    ]
    ctx = _MockCtaContext({"SSE.STK.600001+": bars}, date=20261225)
    got = fetch_bars(ctx, "SSE.STK.600001", 4, exclude_current_day=True)
    assert ctx.calls[-1] == ("SSE.STK.600001+", "d1", 5, False)
    assert len(got) == 4
    assert got[-1]["date"] == 20261224

    assert run("turtle_trade", ctx, ["SSE.STK.600001"], exclude_current_day=True, params={"window": 3}) == []
    assert len(run("turtle_trade", ctx, ["SSE.STK.600001"], exclude_current_day=False, params={"window": 3})) == 1

    # Minute bars with date=0 and WT encoded time=(YYYYMMDD-19900000)*10000+HHMM
    min_nd = _FakeNdarraySlice(
        [
            {"date": 0, "time": (20261224 - 19900000) * 10000 + 1500, "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.3, "volume": 100.0, "turnover": 2e8},
            {"date": 0, "time": (20261225 - 19900000) * 10000 + 1030, "open": 10.3, "high": 12.0, "low": 10.2, "close": 11.9, "volume": 500.0, "turnover": 5e8},
        ],
        ("date", "time", "open", "high", "low", "close", "volume", "turnover"),
    )
    min_ctx = _MockCtaContext({"SSE.STK.600001+": min_nd}, date=20261225)
    min_got = fetch_bars(min_ctx, "SSE.STK.600001", 2, period="m5", exclude_current_day=True)
    assert len(min_got) == 1
    assert min_got[0]["date"] == 20261224

    # Columnar minute bars with YYYYMMDDHHMM bartimes
    col_min = _FakeColumnarSlice(
        opens=[10.0, 11.0],
        highs=[10.5, 12.0],
        lows=[9.8, 10.2],
        closes=[10.3, 11.9],
        volumes=[100.0, 500.0],
        bartimes=[202612241500, 202612251030],
    )
    col_ctx = _MockCtaContext({"SSE.STK.600001+": col_min}, date=20261225)
    col_got = fetch_bars(col_ctx, "SSE.STK.600001", 2, period="m5", exclude_current_day=True)
    assert len(col_got) == 1
    assert col_got[0]["date"] == 20261224


def test_builtin_turtle_trade_rules():
    pass_bars = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], money=3e8, volume=900.0)
    low_turnover = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], money=5e7, volume=900.0)
    zero_money_pass = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], money=0.0, volume=777.0)
    bearish_last = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], money=3e8, bullish_last=False)
    no_breakout = _make_bars([10.0, 10.0, 10.0, 10.0, 10.02], money=3e8)
    # Breakout above prior high_n=10.05? Ensure close <= prev_close fails:
    gap_down_bars = [
        {"date": 20261201, "open": 9.0, "high": 9.5, "low": 8.9, "close": 9.2, "volume": 100, "money": 3e8},
        {"date": 20261202, "open": 9.0, "high": 9.5, "low": 8.9, "close": 9.3, "volume": 100, "money": 3e8},
        {"date": 20261203, "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.5, "volume": 100, "money": 3e8},
        {"date": 20261204, "open": 10.2, "high": 10.7, "low": 10.1, "close": 10.6, "volume": 100, "money": 3e8},
    ]
    gap_down_bars[-1]["high"] = 10.8
    gap_down_bars[-2]["high"] = 10.4
    gap_down_bars[-1]["close"] = 10.45
    gap_down_bars[-2]["close"] = 10.5

    ctx = MemoryBarContext(
        {
            "PASS": pass_bars,
            "LOW_MONEY": low_turnover,
            "ZERO_MONEY": zero_money_pass,
            "BEAR": bearish_last,
            "NO_BRK": no_breakout,
            "DOWN_PREV": gap_down_bars,
            "SHORT": pass_bars[-2:],
        }
    )
    picks = run("turtle_trade", ctx, ["PASS", "LOW_MONEY", "BEAR", "NO_BRK", "DOWN_PREV", "SHORT"], params={"window": 3})
    assert [p.code for p in picks] == ["PASS"]
    assert picks[0].score == pytest.approx(3e8)

    # Zero min_turnover uses volume fallback when money == 0
    picks_vol = run("turtle_trade", ctx, ["ZERO_MONEY"], params={"window": 3, "min_turnover": 0})
    assert [p.code for p in picks_vol] == ["ZERO_MONEY"]
    assert picks_vol[0].score == pytest.approx(777.0)


def test_builtin_rps_breakout_tie_ranks_and_near_high():
    # Lookback=3 needs 4 bars: base=bars[-4]['close'], last=bars[-1]['close']
    # A: +50%, near high
    # B: +20%, near high (tied with C)
    # C: +20%, near high (tied with B)
    # D: +50%, far from high (peak in middle)
    bars_a = _make_bars([10.0, 11.0, 12.0, 15.0])
    bars_b = _make_bars([10.0, 10.5, 11.0, 12.0])
    bars_c = _make_bars([10.0, 10.5, 11.0, 12.0])
    bars_d = [
        {"date": 1, "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "volume": 100, "money": 1e8},
        {"date": 2, "open": 10.0, "high": 20.0, "low": 9.9, "close": 18.0, "volume": 100, "money": 1e8},
        {"date": 3, "open": 17.0, "high": 17.5, "low": 15.0, "close": 16.0, "volume": 100, "money": 1e8},
        {"date": 4, "open": 14.5, "high": 15.2, "low": 14.0, "close": 15.0, "volume": 100, "money": 1e8},
    ]
    bars_zero_base = _make_bars([0.0, 10.0, 11.0, 12.0])

    ctx = MemoryBarContext({"A": bars_a, "B": bars_b, "C": bars_c, "D": bars_d, "Z": bars_zero_base})
    # Duplicate/adjusted "A+" and "A-" must collapse to bare "A" and not skew rank denominator.
    # Average ranks: B,C -> (1+2)/2 = 1.5 -> 37.5%; A,D -> (3+4)/2 = 3.5 -> 87.5%
    picks = run(
        "rps_breakout",
        ctx,
        ["A+", "A-", "B+", "C-", "D", "Z"],
        params={"period": 3, "threshold": 0.0, "near_high_ratio": 0.90},
    )
    scores = {p.code: p.score for p in picks}
    assert "Z" not in scores
    assert "D" not in scores  # 15.0 < 20.0 * 0.90
    assert scores["A"] == pytest.approx(87.5)
    assert scores["B"] == pytest.approx(37.5)
    assert scores["C"] == pytest.approx(37.5)
    assert [p.code for p in picks] == ["A", "B", "C"]

    # High threshold keeps only A
    strict = run(
        "rps_breakout",
        ctx,
        ["A", "B", "C", "D"],
        params={"period": 3, "threshold": 80.0, "near_high_ratio": 0.90},
    )
    assert [p.code for p in strict] == ["A"]


def test_builtin_ma_volume_rules():
    pass_bars = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], volume=100.0)
    pass_bars[-1]["volume"] = 200.0  # vol_ratio = 2.0

    low_vol = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], volume=100.0)
    low_vol[-1]["volume"] = 120.0

    bear = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], volume=100.0, bullish_last=False)
    bear[-1]["volume"] = 250.0

    below_sma = _make_bars([12.0, 12.0, 12.0, 12.0, 10.0], volume=100.0)
    below_sma[-1]["volume"] = 250.0

    zero_avg_vol = _make_bars([10.0, 10.0, 10.0, 10.0, 11.0], volume=0.0)
    zero_avg_vol[-1]["volume"] = 200.0

    ctx = MemoryBarContext(
        {
            "PASS": pass_bars,
            "LOW_VOL": low_vol,
            "BEAR": bear,
            "BELOW_SMA": below_sma,
            "ZERO_VOL": zero_avg_vol,
        }
    )
    picks = run(
        "ma_volume",
        ctx,
        ["PASS", "LOW_VOL", "BEAR", "BELOW_SMA", "ZERO_VOL"],
        params={"ma_window": 5, "vol_window": 3, "vol_mult": 1.5},
    )
    assert [p.code for p in picks] == ["PASS"]
    assert picks[0].score == pytest.approx(2.0)


def test_builtin_high_tight_flag_rules():
    params = {
        "momentum_window": 6,
        "consolidation_window": 3,
        "vol_window": 4,
        "min_momentum_ratio": 1.6,
        "max_consolidation_ratio": 1.15,
        "min_high_level_ratio": 0.8,
        "max_vol_ratio": 0.6,
    }

    def _htf(lows: list[float], highs: list[float], vols: list[float]) -> list[dict]:
        return [
            {
                "date": 20261201 + i,
                "open": (l + h) / 2,
                "high": h,
                "low": l,
                "close": (l + h) / 2,
                "volume": v,
                "money": 1e8,
            }
            for i, (l, h, v) in enumerate(zip(lows, highs, vols))
        ]

    ctx = MemoryBarContext(
        {
            "PASS": _htf([10, 12, 14, 15, 15, 15.2], [12, 15, 18, 16.5, 16.2, 16.0], [100, 100, 100, 100, 100, 50]),
            "FAIL_MOM": _htf([10, 11, 12, 14, 14, 14.2], [11, 13, 15, 15, 15, 15], [100, 100, 100, 100, 100, 50]),
            "FAIL_CONSOL": _htf([10, 12, 14, 14.5, 15, 15], [12, 15, 18, 17.5, 16.2, 16.0], [100, 100, 100, 100, 100, 50]),
            "FAIL_LEVEL": _htf([10, 12, 16, 15, 15, 15], [12, 15, 20, 16, 16, 16], [100, 100, 100, 100, 100, 50]),
            "FAIL_VOL": _htf([10, 12, 14, 15, 15, 15.2], [12, 15, 18, 16.5, 16.2, 16.0], [100, 100, 100, 100, 100, 65]),
            "SHORT": _htf([10, 12, 14, 15, 15], [12, 15, 18, 16.5, 16.2], [100, 100, 100, 100, 50]),
        }
    )
    picks = run(
        "high_tight_flag",
        ctx,
        ["PASS", "FAIL_MOM", "FAIL_CONSOL", "FAIL_LEVEL", "FAIL_VOL", "SHORT"],
        params=params,
    )
    assert [p.code for p in picks] == ["PASS"]
    assert picks[0].score == pytest.approx(1.8)


def test_builtin_limit_up_shakeout_rules():
    def _b3(prev2_c: float, prev1_c: float, prev1_v: float, op: float, cl: float, lo: float, vol: float) -> list[dict]:
        return [
            {"date": 20261201, "open": prev2_c, "high": prev2_c, "low": prev2_c, "close": prev2_c, "volume": 100, "money": 1e8},
            {"date": 20261202, "open": prev2_c, "high": prev1_c, "low": prev2_c, "close": prev1_c, "volume": prev1_v, "money": 1e8},
            {"date": 20261203, "open": op, "high": max(op, cl), "low": lo, "close": cl, "volume": vol, "money": 1e8},
        ]

    ctx = MemoryBarContext(
        {
            "PASS": _b3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 250),
            "FAIL_NO_LU": _b3(10.0, 10.9, 100, 11.5, 11.2, 10.9, 250),
            "FAIL_BULL": _b3(10.0, 11.0, 100, 11.1, 11.5, 11.0, 250),
            "FAIL_VOL": _b3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 200),
            "FAIL_LOW": _b3(10.0, 11.0, 100, 11.5, 11.2, 10.99, 250),
            "SHORT": _b3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 250)[:2],
        }
    )
    picks = run("limit_up_shakeout", ctx, ["PASS", "FAIL_NO_LU", "FAIL_BULL", "FAIL_VOL", "FAIL_LOW", "SHORT"])
    assert [p.code for p in picks] == ["PASS"]
    assert picks[0].score == pytest.approx(2.5)


def test_builtin_uptrend_limit_down_rules():
    params = {"short_ma": 2, "long_ma": 4, "vol_window": 3, "limit_down_ratio": 0.905, "vol_mult": 2.0}

    def _with_vols(closes: list[float], vols: list[float]) -> list[dict]:
        bars = _make_bars(closes)
        for b, v in zip(bars, vols):
            b["volume"] = v
        return bars

    ctx = MemoryBarContext(
        {
            "PASS": _with_vols([10, 10, 12, 12, 10.8], [100, 100, 100, 100, 1000]),
            "FAIL_TREND": _with_vols([12, 12, 10, 10, 9.0], [100, 100, 100, 100, 1000]),
            "FAIL_DROP": _with_vols([10, 10, 12, 12, 11.0], [100, 100, 100, 100, 1000]),
            "FAIL_VOL": _with_vols([10, 10, 12, 12, 10.8], [100, 100, 100, 100, 400]),
            "SHORT": _with_vols([10, 10, 12, 10.8], [100, 100, 100, 1000]),
        }
    )
    picks = run("uptrend_limit_down", ctx, ["PASS", "FAIL_TREND", "FAIL_DROP", "FAIL_VOL", "SHORT"], params=params)
    assert [p.code for p in picks] == ["PASS"]
    assert picks[0].score == pytest.approx(2.5)


def test_run_pipeline_chaining_merging_and_top_n():
    # A: passes both rps_breakout & turtle_trade, higher turnover
    # B: passes both rps_breakout & turtle_trade, lower turnover
    # C: passes rps_breakout only (not bullish last)
    bars_a = _make_bars([10.0, 10.0, 10.0, 10.0, 15.0], money=4e8, volume=1000.0)
    bars_b = _make_bars([10.0, 10.0, 10.0, 10.0, 14.0], money=2e8, volume=1000.0)
    bars_c = _make_bars([10.0, 10.0, 10.0, 10.0, 16.0], money=5e8, bullish_last=False)
    bars_d = _make_bars([10.0, 10.0, 10.0, 10.0, 9.0], money=5e8)

    ctx = MemoryBarContext({"A": bars_a, "B": bars_b, "C": bars_c, "D": bars_d})
    picks = run_pipeline(
        ["rps_breakout", "turtle_trade"],
        ctx,
        ["A", "B", "C", "D"],
        params={
            "rps_breakout": {"period": 3, "threshold": 50.0, "near_high_ratio": 0.85},
            "turtle_trade": {"window": 3, "min_turnover": 1e8},
        },
    )
    assert [p.code for p in picks] == ["A", "B"]
    assert "; " in picks[0].reason
    assert set(picks[0].meta.keys()) == {"rps_breakout", "turtle_trade"}
    assert picks[0].score == pytest.approx(4e8)

    # top_n truncation
    top1 = run_pipeline(
        ["rps_breakout", "turtle_trade"],
        ctx,
        ["A", "B", "C", "D"],
        top_n=1,
        params={
            "rps_breakout": {"period": 3, "threshold": 50.0, "near_high_ratio": 0.85},
            "turtle_trade": {"window": 3, "min_turnover": 1e8},
        },
    )
    assert [p.code for p in top1] == ["A"]

    # Non-finite score filtering + flat params
    class _TestCustom:
        name = "_test_nonfinite_filter"
        description = "test"

        def screen(self, ctx, universe, *, period="d1", adjust="hfq", exclude_current_day=False, params=None):
            return [
                Pick(code="NAN_CODE", score=math.nan, reason="nan"),
                Pick(code="OK_CODE", score=float((params or {}).get("boost", 1.0)), reason="ok"),
            ]

    register(_TestCustom())
    try:
        custom_picks = run_pipeline(["_test_nonfinite_filter"], ctx, ["A"], params={"boost": 7.0})
        assert [p.code for p in custom_picks] == ["OK_CODE"]
        assert custom_picks[0].score == pytest.approx(7.0)
    finally:
        with screener.core._REGISTRY_LOCK:
            screener.core._REGISTRY.pop("_test_nonfinite_filter", None)


def test_load_universe(tmp_path: Path):
    contracts = tmp_path / "contracts.json"
    contracts.write_text(
        json.dumps(
            {
                "SSE": {"600519": {"product": "STK", "code": "600519"}},
                "CFFEX": {"IF2406": {"product": "IF", "code": "IF2406"}},
            }
        ),
        encoding="utf-8",
    )
    ufile = tmp_path / "universe.txt"
    ufile.write_text(
        "# comment line\n\nSZSE.STK.000001\nSSE.STK.600519\n",
        encoding="utf-8",
    )
    universe = load_universe(
        codes="SZSE.STK.000002, SSE.STK.600000",
        contracts_path=contracts,
        universe_file=ufile,
    )
    assert universe == [
        "CFFEX.IF.IF2406",
        "SSE.STK.600000",
        "SSE.STK.600519",
        "SZSE.STK.000001",
        "SZSE.STK.000002",
    ]


def test_cli_list_json():
    proc = subprocess.run(
        [sys.executable, "-m", "strategies.screener", "--list", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    names = {item["name"] for item in payload}
    expected = {
        "turtle_trade",
        "rps_breakout",
        "ma_volume",
        "high_tight_flag",
        "limit_up_shakeout",
        "uptrend_limit_down",
    }
    assert expected.issubset(names)
    assert {s.name for s in list_screeners()}.issuperset(expected)
    assert get("TURTLE_TRADE").name == "turtle_trade"
    assert screener.int_param({"w": math.nan}, "w", 20, 2) == 20
    assert screener.int_param({"w": math.inf}, "w", 20, 2) == 20
    assert screener.float_param({"r": math.nan}, "r", 1.5, 0.0) == 1.5
    assert screener.float_param({"r": -math.inf}, "r", 1.5, 0.0) == 1.5
