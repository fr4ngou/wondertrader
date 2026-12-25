"""Core protocols, data helpers, and thread-safe screener registry.

Intentionally uses only the Python standard library so it imports cleanly in
both the Guanheng and ``wtpy`` virtual environments.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from strategies.stdcode import strip_exright_suffix


@runtime_checkable
class BarContext(Protocol):
    """Minimal read-only bar context satisfied by CTA/SEL/HFT and DtServo contexts."""

    def stra_get_bars(self, stdCode: str, period: str, count: int): ...

    def stra_get_date(self) -> int: ...


@dataclass(frozen=True)
class Pick:
    """A single screener hit."""

    code: str
    score: float
    reason: str
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "score": float(self.score),
            "reason": self.reason,
            "meta": dict(self.meta),
        }


@runtime_checkable
class Screener(Protocol):
    """Interface for single- or cross-sectional stock/contract screeners."""

    name: str
    description: str

    def screen(
        self,
        ctx: BarContext,
        universe: Sequence[str],
        *,
        period: str = "d1",
        adjust: str = "hfq",
        exclude_current_day: bool = False,
        params: dict[str, Any] | None = None,
    ) -> list[Pick]: ...


def format_code(code: str, adjust: str = "hfq") -> str:
    """Normalize a standard code with the requested adjustment suffix.

    Trailing ``+``/``-`` suffixes are stripped before applying:
    - ``'hfq'`` -> ``+``
    - ``'qfq'`` -> ``-``
    - ``'none'`` -> ``''``
    """
    if not isinstance(code, str):
        raise ValueError(f"code must be a string, got {type(code).__name__}")
    base = strip_exright_suffix(code)
    if not base:
        raise ValueError(f"code must not be empty: {code!r}")

    if not isinstance(adjust, str):
        raise ValueError(f"adjust must be a string, got {type(adjust).__name__}")
    adj = adjust.strip().lower()
    if adj == "hfq":
        return f"{base}+"
    if adj == "qfq":
        return f"{base}-"
    if adj == "none":
        return base
    raise ValueError(f"invalid adjust mode {adjust!r}; expected 'hfq', 'qfq', or 'none'")


def _bar_trade_date(date_val: Any, time_val: Any = None) -> int:
    """Resolve trading date ``YYYYMMDD`` from a daily ``date`` or minute ``time``/``bartime``."""
    try:
        d = int(date_val) if date_val is not None else 0
    except (TypeError, ValueError):
        d = 0
    if d > 0:
        return d // 10000 if d > 99999999 else d
    if time_val is not None:
        try:
            t = int(time_val)
        except (TypeError, ValueError):
            t = 0
        if t >= 199000000000:
            return t // 10000
        if t > 99999999:
            return t // 10000 + 19900000
    return 0


def _clean_bar(
    *,
    date: Any,
    time_val: Any = None,
    open_px: Any,
    high_px: Any,
    low_px: Any,
    close_px: Any,
    volume: Any,
    money: Any,
) -> dict[str, float | int] | None:
    try:
        o = float(open_px)
        h = float(high_px)
        l = float(low_px)
        c = float(close_px)
        v = float(volume)
        m = float(money)
    except (TypeError, ValueError):
        return None
    if not (
        math.isfinite(o)
        and math.isfinite(h)
        and math.isfinite(l)
        and math.isfinite(c)
        and math.isfinite(v)
        and math.isfinite(m)
    ):
        return None
    d = _bar_trade_date(date, time_val)
    return {
        "date": d,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": v,
        "money": m,
    }


def _extract_from_mapping(row: Mapping[str, Any]) -> dict[str, float | int] | None:
    if "volume" in row:
        vol = row["volume"]
    elif "vol" in row:
        vol = row["vol"]
    else:
        vol = 0.0

    if "money" in row:
        mon = row["money"]
    elif "turnover" in row:
        mon = row["turnover"]
    else:
        mon = 0.0

    return _clean_bar(
        date=row.get("date", row.get("bartime", 0)),
        time_val=row.get("time"),
        open_px=row.get("open", math.nan),
        high_px=row.get("high", math.nan),
        low_px=row.get("low", math.nan),
        close_px=row.get("close", math.nan),
        volume=vol,
        money=mon,
    )


def _extract_from_ndarray(arr: Any) -> list[dict[str, float | int]]:
    names = getattr(getattr(arr, "dtype", None), "names", None)
    if not names:
        out: list[dict[str, float | int]] = []
        for row in arr:
            if isinstance(row, Mapping):
                bar = _extract_from_mapping(row)
                if bar is not None:
                    out.append(bar)
        return out

    has_date = "date" in names
    has_time = "time" in names
    vol_key = "volume" if "volume" in names else ("vol" if "vol" in names else None)
    money_key = "money" if "money" in names else ("turnover" if "turnover" in names else None)

    out = []
    for row in arr:
        bar = _clean_bar(
            date=row["date"] if has_date else 0,
            time_val=row["time"] if has_time else None,
            open_px=row["open"] if "open" in names else math.nan,
            high_px=row["high"] if "high" in names else math.nan,
            low_px=row["low"] if "low" in names else math.nan,
            close_px=row["close"] if "close" in names else math.nan,
            volume=row[vol_key] if vol_key is not None else 0.0,
            money=row[money_key] if money_key is not None else 0.0,
        )
        if bar is not None:
            out.append(bar)
    return out


def _extract_from_columnar(raw: Any) -> list[dict[str, float | int]]:
    opens = raw.opens
    highs = raw.highs
    lows = raw.lows
    closes = raw.closes
    volumes = raw.volumes
    bartimes = getattr(raw, "bartimes", None)
    money = getattr(raw, "money", None)
    if money is None:
        money = getattr(raw, "turnovers", None)

    n = min(len(opens), len(highs), len(lows), len(closes), len(volumes))
    if bartimes is not None:
        n = min(n, len(bartimes))
    if money is not None:
        n = min(n, len(money))

    out: list[dict[str, float | int]] = []
    for i in range(n):
        bar = _clean_bar(
            date=bartimes[i] if bartimes is not None else 0,
            open_px=opens[i],
            high_px=highs[i],
            low_px=lows[i],
            close_px=closes[i],
            volume=volumes[i],
            money=money[i] if money is not None else 0.0,
        )
        if bar is not None:
            out.append(bar)
    return out


def extract_bars(raw: Any) -> list[dict[str, float | int]]:
    """Normalize bar containers into clean finite OHLCV bar dicts.

    Supports:
    1. ``None`` -> ``[]``
    2. ``WTSTSSlice``/``WtNpKline``-like objects with ``.ndarray``
    3. ``WTSTSSlice``-like objects with ``.opens``, ``.highs``, ``.lows``,
       ``.closes``, ``.volumes`` (and optional ``.bartimes``, ``.money``,
       ``.turnovers``)
    4. ``pandas.DataFrame``-like objects via ``.to_dict(orient='records')``
    5. Sequences/iterables of dicts
    """
    if raw is None:
        return []

    arr = getattr(raw, "ndarray", None)
    if arr is not None:
        return _extract_from_ndarray(arr)

    if all(hasattr(raw, attr) for attr in ("opens", "highs", "lows", "closes", "volumes")):
        return _extract_from_columnar(raw)

    to_dict = getattr(raw, "to_dict", None)
    if callable(to_dict):
        records = to_dict(orient="records")
        out: list[dict[str, float | int]] = []
        for row in records:
            if isinstance(row, Mapping):
                bar = _extract_from_mapping(row)
                if bar is not None:
                    out.append(bar)
        return out

    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes, Mapping)):
        out = []
        for row in raw:
            if isinstance(row, Mapping):
                bar = _extract_from_mapping(row)
                if bar is not None:
                    out.append(bar)
        return out

    return []


def fetch_bars(
    ctx: BarContext,
    code: str,
    count: int,
    *,
    period: str = "d1",
    adjust: str = "hfq",
    exclude_current_day: bool = False,
) -> list[dict[str, float | int]]:
    """Fetch, normalize, and optionally trim today's unclosed bar from ``ctx``."""
    target = int(count)
    if target <= 0:
        return []
    req_count = target + (1 if exclude_current_day else 0)
    std_code = format_code(code, adjust)
    raw = ctx.stra_get_bars(std_code, period, req_count)
    bars = extract_bars(raw)
    if exclude_current_day and bars:
        cur_date = int(ctx.stra_get_date() or 0)
        while bars and cur_date > 0 and _bar_trade_date(bars[-1]["date"]) == cur_date:
            bars.pop()
    if len(bars) > target:
        bars = bars[-target:]
    return bars


_REGISTRY_LOCK = RLock()
_REGISTRY: dict[str, Screener] = {}


def _norm_name(name: str) -> str:
    return name.strip().lower()


def _unique_universe(universe: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in universe:
        code = strip_exright_suffix(raw)
        if not code or code in seen:
            continue
        seen.add(code)
        out.append(code)
    return out


def register(screener: Screener) -> None:
    """Register a screener by its ``name`` (thread-safe, case-insensitive)."""
    name = getattr(screener, "name", "")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("screener must have a non-empty string 'name'")
    with _REGISTRY_LOCK:
        _REGISTRY[_norm_name(name)] = screener


def get(name: str) -> Screener:
    """Look up a registered screener by name (case-insensitive)."""
    key = _norm_name(name)
    with _REGISTRY_LOCK:
        try:
            return _REGISTRY[key]
        except KeyError as exc:
            available = ", ".join(sorted(_REGISTRY))
            raise KeyError(f"unknown screener {name!r}; available: [{available}]") from exc


def list_screeners() -> list[Screener]:
    """Return all registered screeners sorted by name."""
    with _REGISTRY_LOCK:
        return [_REGISTRY[k] for k in sorted(_REGISTRY)]


def run(
    name: str,
    ctx: BarContext,
    universe: Sequence[str],
    *,
    period: str = "d1",
    adjust: str = "hfq",
    top_n: int = 0,
    exclude_current_day: bool = False,
    params: dict[str, Any] | None = None,
) -> list[Pick]:
    """Execute a single registered screener and sort/limit its picks."""
    screener = get(name)
    raw_picks = screener.screen(
        ctx,
        _unique_universe(universe),
        period=period,
        adjust=adjust,
        exclude_current_day=exclude_current_day,
        params=params,
    )
    picks = []
    for p in raw_picks:
        if not math.isfinite(float(p.score)):
            continue
        clean_code = strip_exright_suffix(p.code)
        if clean_code != p.code:
            p = Pick(code=clean_code, score=p.score, reason=p.reason, meta=dict(p.meta))
        picks.append(p)
    picks.sort(key=lambda p: (-float(p.score), p.code))
    if top_n > 0:
        picks = picks[:top_n]
    return picks


def _stage_params(
    screener_name: str,
    names: Sequence[str],
    params: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not params:
        return None
    norm_stage = _norm_name(screener_name)
    name_set = {_norm_name(n) for n in names}
    nested = False
    matched: dict[str, Any] | None = None
    for k, v in params.items():
        nk = _norm_name(str(k))
        if nk not in name_set:
            continue
        if isinstance(v, Mapping):
            nested = True
            if nk == norm_stage:
                matched = dict(v)
    if nested:
        return matched
    return dict(params)


def run_pipeline(
    names: Sequence[str],
    ctx: BarContext,
    universe: Sequence[str],
    *,
    period: str = "d1",
    adjust: str = "hfq",
    top_n: int = 0,
    exclude_current_day: bool = False,
    params: dict[str, Any] | None = None,
) -> list[Pick]:
    """AND-chain multiple screeners sequentially.

    ``params`` may be either a flat parameter dict forwarded to every stage or a
    per-screener mapping keyed by screener name (e.g. ``{"rps_breakout": {"threshold": 85}}``).
    Reasons are joined with ``'; '``, meta is nested under each screener's name,
    and final stage ordering is preserved.
    """
    stage_names = [n for n in names if n]
    if not stage_names:
        return []

    current_universe = list(universe)
    merged_reasons: dict[str, list[str]] = {}
    merged_meta: dict[str, dict[str, Any]] = {}
    final_picks: list[Pick] = []

    for idx, stage_name in enumerate(stage_names):
        stage_params = _stage_params(stage_name, stage_names, params)
        picks = run(
            stage_name,
            ctx,
            current_universe,
            period=period,
            adjust=adjust,
            top_n=0,
            exclude_current_day=exclude_current_day,
            params=stage_params,
        )
        if not picks:
            return []
        for pick in picks:
            if pick.reason:
                merged_reasons.setdefault(pick.code, []).append(pick.reason)
            merged_meta.setdefault(pick.code, {})[stage_name] = dict(pick.meta)
        current_universe = [pick.code for pick in picks]
        if idx == len(stage_names) - 1:
            final_picks = picks

    result = [
        Pick(
            code=pick.code,
            score=pick.score,
            reason="; ".join(merged_reasons.get(pick.code, [])),
            meta=merged_meta.get(pick.code, {}),
        )
        for pick in final_picks
    ]
    if top_n > 0:
        result = result[:top_n]
    return result


def int_param(params: dict[str, Any] | None, key: str, default: int, minimum: int) -> int:
    """Read an integer screener parameter with a lower bound."""
    if not params or key not in params or params[key] is None:
        return default
    raw = params[key]
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, int(val))


def float_param(
    params: dict[str, Any] | None,
    key: str,
    default: float,
    minimum: float | None = None,
) -> float:
    """Read a floating-point screener parameter with an optional lower bound."""
    if not params or key not in params or params[key] is None:
        return default
    raw = params[key]
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    if minimum is not None:
        return max(minimum, val)
    return val
