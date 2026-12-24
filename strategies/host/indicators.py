"""Opt-in stateful TA-Lib 0.8.4 stream indicator chain for strategies.host.

Design alignment with Go ``pkg/indicator``:
- Zero third-party handle types leak into strategy code; all snapshots are immutable
  plain-Python dataclasses with ``MappingProxyType`` maps and detached ``BarValue``.
- Bind indicators per series (same indicator name allowed across distinct SeriesKeys)
  before warmup/freeze; calling ``bind_*`` after freeze raises ``IndicatorChainFrozenError``.
- Short-history caching: empirically verified against TA-Lib 0.8.4, ``stream.SMA`` /
  ``stream.EMA`` raise ``InsufficientHistory`` below ``window`` bars and ``stream.MACD``
  raises below ``slow + signal - 1`` bars. Closed closes are cached in a bounded buffer
  until enough history accumulates, returning ``ready=False`` (``value=math.nan``).
- Gap staging & bounded continuity-checked backfill: if ``on_bar`` arrives after a
  missing intermediate bar, it is STAGED (never fed ahead into EMA/MACD). Before
  ``on_calculate``, at most ONE bounded ``get_bars`` backfill checks monotonicity,
  conflicts, anchor coverage (``<= last_close``), intraday slot continuity, and
  ``<= expected_closed`` cutoff, then replays missing bars chronologically.
- Continuity across sessions: ``on_session_end`` does NOT release continuous indicator
  handles; state persists to the next trading day and is released only on
  ``unregister_series``, ``reset_series``, or final run shutdown (``release()``).

Supported period & session boundaries:
- Supported periods: ``m<N>`` (explicit positive integer minutes, e.g. ``m1``, ``m5``,
  ``m15``, ``m30``, ``m60``) and ``d1``. Bare ``m``/``d``, multi-day ``d2+``, weekly,
  monthly, or second bars are explicitly rejected with ``ValueError``.
- Cross-session & overnight handling: ``SessionCloseResolver`` reads WT ``sessions.json``
  ``sections`` and ``offset`` (minutes shifted to align night sessions onto the next
  trading day, mirroring WT ``WTSSessionInfo``). If a minute multiplier ``N`` does not
  evenly divide a trading section, section-end clamping follows WT ``minuteToTime``.
- Calendar boundary: when a trading calendar (``local_days`` format) or explicit
  ``trading_days`` list is provided, prior-trading-day fallback skips weekends/holidays.
  Without a calendar, weekday fallback (Mon-Fri) is used as a documented approximation.
  For ``d1``, continuity validation is enabled by default (``allow_sparse_bars=False``):
  pass ``calendar`` / ``trading_days`` so holidays are skipped, or opt in to
  ``allow_sparse_bars=True`` for securities with suspensions/sparse bars (the chain
  NEVER fabricates fake bars for suspended or holiday slots).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import Enum
import math
import re
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

_PERIOD_RE = re.compile(r"^([md])([1-9]\d*)$")
WT_TIME_BASE = 199_000_000_000
_WT_TIME_BASE = WT_TIME_BASE
_OHLCV_TOL = 1e-9


class IndicatorChainFrozenError(RuntimeError):
    """Raised when attempting to bind indicators after warmup/freeze."""


class BarConflictError(ValueError):
    """Raised when two bars share the same close_time with conflicting OHLCV values."""


class NonMonotonicBarError(ValueError):
    """Raised when warmup or backfill bars are not strictly ascending in close_time."""


class BarStatus(str, Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    LATE = "late"
    STAGED_GAP = "staged_gap"
    FUTURE_REJECTED = "future_rejected"
    CONFLICT = "conflict"
    SKIPPED_MISSING = "skipped_missing"


def parse_std_code(std_code: str) -> tuple[str, str]:
    """Return ``(base_symbol, adjustment)`` where adjustment is ``none|qfq|hfq``."""
    s = (std_code or "").strip()
    if not s:
        raise ValueError("std_code must be non-empty")
    if s.endswith("-"):
        adj, base = "qfq", s[:-1]
    elif s.endswith("+"):
        adj, base = "hfq", s[:-1]
    else:
        adj, base = "none", s
    if not base:
        raise ValueError(f"invalid std_code: {std_code!r}")
    return base, adj


def normalize_period(period: str) -> str:
    """Normalize and validate supported bar periods (``m<N>`` or ``d1``)."""
    p = (period or "").strip().lower()
    m = _PERIOD_RE.fullmatch(p)
    if not m:
        raise ValueError(
            f"unsupported bar period {period!r}; expected explicit multiplier 'm<N>' or 'd1'"
        )
    unit, mult = m.group(1), int(m.group(2))
    if unit == "d" and mult != 1:
        raise ValueError(f"unsupported daily multiplier {period!r}; only 'd1' is supported")
    return f"{unit}{mult}"


def bar_close_time(period: str, bar_date: int, raw_time: int) -> int:
    """Convert WT bar ``(date, time)`` to comparable label (``YYYYMMDD`` or ``YYYYMMDDHHMM``)."""
    norm = normalize_period(period)
    if norm == "d1":
        return int(bar_date)
    if raw_time >= 10000:
        return int(raw_time) + _WT_TIME_BASE
    if raw_time > 0 and bar_date > 0:
        return int(bar_date) * 10000 + int(raw_time)
    return int(bar_date) * 10000


def schedule_close_time(period: str, cur_date: int, cur_time: int) -> int:
    """Convert WT schedule ``(cur_date, cur_time)`` to the same scale as ``bar_close_time``."""
    norm = normalize_period(period)
    if norm == "d1":
        return int(cur_date)
    return int(cur_date) * 10000 + int(cur_time)


@dataclass(frozen=True)
class SeriesKey:
    symbol: str
    period: str
    adjustment: str = "none"

    @classmethod
    def make(cls, std_code: str, period: str) -> "SeriesKey":
        sym, adj = parse_std_code(std_code)
        norm = normalize_period(period)
        return cls(symbol=sym, period=norm, adjustment=adj)

    @property
    def wt_code(self) -> str:
        suffix = "-" if self.adjustment == "qfq" else ("+" if self.adjustment == "hfq" else "")
        return self.symbol + suffix

    @property
    def is_daily(self) -> bool:
        return self.period == "d1"

    @property
    def minutes(self) -> int:
        if self.is_daily:
            return 0
        return int(self.period[1:])

    def __str__(self) -> str:
        return f"{self.symbol}#{self.period}#{self.adjustment}"


@dataclass(frozen=True)
class BarValue:
    """Immutable bar value detached from C++ / NumPy structured buffer memory."""
    date: int
    raw_time: int
    close_time: int
    open: float
    high: float
    low: float
    close: float
    settle: float = 0.0
    money: float = 0.0
    volume: float = 0.0
    hold: float = 0.0
    add: float = 0.0

    def conflicts_with(self, other: "BarValue", tol: float = _OHLCV_TOL) -> bool:
        for attr in ("open", "high", "low", "close", "volume", "settle", "hold"):
            a, b = getattr(self, attr), getattr(other, attr)
            if math.isnan(a) and math.isnan(b):
                continue
            if math.isnan(a) or math.isnan(b) or abs(a - b) > tol:
                return True
        return False


def _coerce_bar_value(period: str, raw: Any) -> BarValue:
    if isinstance(raw, BarValue):
        return raw
    if isinstance(raw, Mapping):
        d = int(raw.get("date", 0))
        rt = int(raw.get("time", raw.get("raw_time", 0)))
        ct = int(raw["close_time"]) if "close_time" in raw else bar_close_time(period, d, rt)
        return BarValue(
            date=d,
            raw_time=rt,
            close_time=ct,
            open=float(raw.get("open", 0.0)),
            high=float(raw.get("high", 0.0)),
            low=float(raw.get("low", 0.0)),
            close=float(raw.get("close", 0.0)),
            settle=float(raw.get("settle", 0.0)),
            money=float(raw.get("money", raw.get("turnover", 0.0))),
            volume=float(raw.get("vol", raw.get("volume", 0.0))),
            hold=float(raw.get("hold", raw.get("open_interest", 0.0))),
            add=float(raw.get("add", raw.get("diff", 0.0))),
        )
    # NumPy void / structured scalar / ctypes struct
    names = getattr(getattr(raw, "dtype", None), "names", None)
    if names is not None:
        def _g(k: str, alt: str | None = None, default: float = 0.0):
            if k in names:
                return raw[k]
            if alt and alt in names:
                return raw[alt]
            return default

        d = int(_g("date", default=0))
        rt = int(_g("time", default=0))
        return BarValue(
            date=d,
            raw_time=rt,
            close_time=bar_close_time(period, d, rt),
            open=float(_g("open")),
            high=float(_g("high")),
            low=float(_g("low")),
            close=float(_g("close")),
            settle=float(_g("settle")),
            money=float(_g("turnover", "money")),
            volume=float(_g("volume", "vol")),
            hold=float(_g("open_interest", "hold")),
            add=float(_g("diff", "add")),
        )
    d = int(getattr(raw, "date", 0))
    rt = int(getattr(raw, "time", 0))
    return BarValue(
        date=d,
        raw_time=rt,
        close_time=bar_close_time(period, d, rt),
        open=float(getattr(raw, "open", 0.0)),
        high=float(getattr(raw, "high", 0.0)),
        low=float(getattr(raw, "low", 0.0)),
        close=float(getattr(raw, "close", 0.0)),
        settle=float(getattr(raw, "settle", 0.0)),
        money=float(getattr(raw, "money", 0.0)),
        volume=float(getattr(raw, "vol", getattr(raw, "volume", 0.0))),
        hold=float(getattr(raw, "hold", 0.0)),
        add=float(getattr(raw, "add", 0.0)),
    )


def extract_bars(period: str, container: Any) -> list[BarValue]:
    """Detach WT ``WtNpKline`` or iterable of bars into immutable ``BarValue`` list."""
    if container is None:
        return []
    arr = getattr(container, "ndarray", None)
    if arr is not None:
        return [_coerce_bar_value(period, row) for row in arr]
    return [_coerce_bar_value(period, row) for row in container]


@dataclass(frozen=True)
class ValueSnapshot:
    value: float
    ready: bool


@dataclass(frozen=True)
class MACDResult:
    dif: float
    signal: float
    hist: float
    ready: bool


@dataclass(frozen=True)
class MultiValueSnapshot:
    fields: Mapping[str, float]
    ready: bool

    def __post_init__(self) -> None:
        if not isinstance(self.fields, MappingProxyType):
            object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def __getitem__(self, key: str) -> float:
        return self.fields[key]

    def get(self, key: str, default: float = math.nan) -> float:
        return self.fields.get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self.fields

    def __len__(self) -> int:
        return len(self.fields)

    def __iter__(self):
        return iter(self.fields)

    def keys(self):
        return self.fields.keys()

    def values(self):
        return self.fields.values()

    def items(self):
        return self.fields.items()


@dataclass(frozen=True)
class IndicatorSnapshot:
    key: SeriesKey
    bar: BarValue
    close_time: int
    sma: Mapping[str, ValueSnapshot]
    ema: Mapping[str, ValueSnapshot]
    macd: Mapping[str, MACDResult]
    all_ready: bool
    aligned: bool = True
    values: Mapping[str, ValueSnapshot] = field(default_factory=lambda: MappingProxyType({}))
    multi: Mapping[str, MultiValueSnapshot] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def ready(self) -> bool:
        return self.all_ready


@dataclass
class IndicatorStats:
    accepted: int = 0
    duplicates: int = 0
    late_dropped: int = 0
    staged_gaps: int = 0
    staged_evicted: int = 0
    future_rejected: int = 0
    conflicts: int = 0
    backfill_attempts: int = 0
    backfill_hits: int = 0
    backfill_bars_replayed: int = 0
    missing_skipped: int = 0


def _validate_hhmm(hhmm: int, label: str) -> int:
    v = int(hhmm)
    hh, mm = v // 100, v % 100
    if v < 0 or hh > 24 or mm >= 60 or (hh == 24 and mm > 0):
        raise ValueError(f"invalid session {label} HHMM value: {hhmm!r}")
    return v


def _hhmm_to_min(hhmm: int) -> int:
    return (hhmm // 100) * 60 + (hhmm % 100)


def _min_to_hhmm(minutes: int) -> int:
    m = minutes % 1440
    return (m // 60) * 100 + (m % 60)


def _parse_yyyymmdd(d: int) -> date:
    return date(d // 10000, (d // 100) % 100, d % 100)


def _fmt_yyyymmdd(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


class SessionCloseResolver:
    """Resolve closed bar labels from WT ``sessions.json`` and optional trading calendar.

    Mirrors ``WTSSessionInfo`` (``offsetTime`` / ``minuteToTime`` / ``getSecMinList``) and
    ``WTSDataFactory`` resampling semantics, defaulting to ``align_by_section=False`` to
    match WonderTrader's ``HisDataReplayer`` / ``WtDtMgr`` default.
    """

    DEFAULT_SESSIONS: dict[str, dict] = {
        "SD0930": {
            "name": "A-Share",
            "offset": 0,
            "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}],
        }
    }

    def __init__(
        self,
        sessions: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        calendar: Mapping[str, Any] | None = None,
        trading_days: Iterable[int] | None = None,
        default_session_id: str = "SD0930",
        align_by_section: bool = False,
    ):
        self._sessions = dict(sessions) if sessions else dict(self.DEFAULT_SESSIONS)
        self._default_session_id = default_session_id
        self._calendar = dict(calendar) if calendar else None
        self._holidays: frozenset[int] = self._parse_holidays(self._calendar)
        self._trading_days = sorted({int(x) for x in trading_days}) if trading_days is not None else None
        self._td_index = {d: i for i, d in enumerate(self._trading_days)} if self._trading_days else None
        self.align_by_section = bool(align_by_section)

    @staticmethod
    def _parse_date_int(raw: Any) -> int | None:
        if isinstance(raw, int):
            return raw if 19000101 <= raw <= 29991231 else None
        s = str(raw).strip().replace("-", "").replace("/", "")
        if len(s) == 8 and s.isdigit():
            val = int(s)
            if 19000101 <= val <= 29991231:
                return val
        return None

    @classmethod
    def _parse_holidays(cls, cal: Mapping[str, Any] | None) -> frozenset[int]:
        """Pre-parse WT ``holidays.json`` (``{"CHINA": [...]}``), ``{"dates": [...]}``,
        or ``market_data`` calendar (``calendar_weekday_closures``) into an O(1) set."""
        if not cal:
            return frozenset()
        out: set[int] = set()
        # 1) market_data format: {"calendar_weekday_closures": {"SH": [20240101, ...], "SZ": [...]}}
        #    or flat list/tuple/set ["2024-01-01", ...]
        closures = cal.get("calendar_weekday_closures")
        if isinstance(closures, Mapping):
            for vals in closures.values():
                if isinstance(vals, (list, tuple, set)):
                    for item in vals:
                        d = cls._parse_date_int(item)
                        if d is not None:
                            out.add(d)
        elif isinstance(closures, (list, tuple, set)):
            for item in closures:
                d = cls._parse_date_int(item)
                if d is not None:
                    out.add(d)
        # 2) Simple {"dates": [...]} format
        dates = cal.get("dates")
        if isinstance(dates, (list, tuple, set)):
            for item in dates:
                d = cls._parse_date_int(item)
                if d is not None:
                    out.add(d)
        # 3) WonderTrader holidays.json format: {"CHINA": ["20080101", ...], ...}
        for k, v in cal.items():
            if k in ("dates", "calendar_weekday_closures", "calendar_coverage", "version"):
                continue
            if isinstance(v, (list, tuple, set)):
                for item in v:
                    d = cls._parse_date_int(item)
                    if d is not None:
                        out.add(d)
        return frozenset(out)

    def _get_session(self, session_id: str | None) -> Mapping[str, Any]:
        if session_id is not None:
            if session_id in self._sessions:
                return self._sessions[session_id]
            raise KeyError(f"unknown session_id {session_id!r}; configured={sorted(self._sessions)}")
        if self._default_session_id in self._sessions:
            return self._sessions[self._default_session_id]
        if self._sessions:
            return next(iter(self._sessions.values()))
        return self.DEFAULT_SESSIONS["SD0930"]

    def _offset_minutes(self, session_id: str | None) -> int:
        off = int(self._get_session(session_id).get("offset", 0))
        if off < 0:
            raise ValueError(f"unsupported negative session offset: {off}")
        return off

    @staticmethod
    def _wt_offset_time(hhmm: int, off_mins: int, align_left: bool) -> int:
        """Exact port of ``WTSSessionInfo::offsetTime(uTime, bAlignLeft)``."""
        if off_mins == 0:
            return hhmm
        cur_min = _hhmm_to_min(hhmm) + off_mins
        if align_left:
            if cur_min >= 1440:
                cur_min -= 1440
            elif cur_min < 0:
                cur_min += 1440
        else:
            if cur_min > 1440:
                cur_min -= 1440
            elif cur_min <= 0:
                cur_min += 1440
        return (cur_min // 60) * 100 + (cur_min % 60)

    def _validated_sections(self, session_id: str | None) -> list[tuple[int, int, int, int, bool]]:
        """Return ``(start_off_min, stop_off_min, start_raw, stop_raw, is_night_section)``.

        Explicitly rejects unsupported specs with ``ValueError``.
        """
        sess = self._get_session(session_id)
        off = self._offset_minutes(session_id)
        raw_secs = list(sess.get("sections", ()))
        if not raw_secs:
            raise ValueError(f"session {session_id or self._default_session_id!r} has empty sections")

        out: list[tuple[int, int, int, int, bool]] = []
        prev_stop = -1
        for sec in raw_secs:
            s_raw = _validate_hhmm(sec["from"], "from")
            e_raw = _validate_hhmm(sec["to"], "to")
            s_off_hhmm = self._wt_offset_time(s_raw, off, align_left=True)
            e_off_hhmm = self._wt_offset_time(e_raw, off, align_left=False)
            s_off = _hhmm_to_min(s_off_hhmm)
            e_off = _hhmm_to_min(e_off_hhmm)
            if e_off <= s_off:
                raise ValueError(
                    f"unsupported session section from={s_raw} to={e_raw} offset={off}: "
                    f"shifted range [{s_off}, {e_off}] is empty or wraps midnight without sufficient offset"
                )
            if s_off < prev_stop:
                raise ValueError(
                    f"unsupported unsorted or overlapping session section from={s_raw} to={e_raw} offset={off}"
                )
            prev_stop = e_off
            is_night = off > 0 and (_hhmm_to_min(s_raw) >= 1440 - off)
            out.append((s_off, e_off, s_raw, e_raw, is_night))
        return out

    def _sec_min_list(self, sections: list[tuple[int, int, int, int, bool]]) -> list[int]:
        """Exact port of ``WTSSessionInfo::getSecMinList()``."""
        totals: list[int] = []
        total = 0
        for s_off, e_off, _, _, _ in sections:
            total += e_off - s_off
            totals.append(total)
        return totals

    def _minute_to_cal_label(
        self,
        trading_day: int,
        prev_day: int,
        u_minutes: int,
        off: int,
        sections: list[tuple[int, int, int, int, bool]],
    ) -> int:
        """Convert cumulative session minutes ``u_minutes`` to ``YYYYMMDDHHMM`` close label."""
        rem = u_minutes
        chosen_off_min = sections[-1][1]
        chosen_night = sections[-1][4]
        for s_off, e_off, _, _, is_night in sections:
            span = e_off - s_off
            if s_off + rem >= e_off:
                rem -= span
                if rem == 0:
                    chosen_off_min = e_off
                    chosen_night = is_night
                    break
            else:
                chosen_off_min = s_off + rem
                chosen_night = is_night
                break

        raw_min = chosen_off_min - off
        if off > 0 and chosen_night:
            if raw_min < 0:
                cal_day = prev_day
                hhmm = _min_to_hhmm(raw_min + 1440)
            else:
                # Post-midnight portion of an overnight section (e.g. FN0100 00:00..01:00):
                # belongs to calendar day immediately after prev_trading_day (handles Fri -> Sat -> Mon).
                cal_day = _fmt_yyyymmdd(_parse_yyyymmdd(prev_day) + timedelta(days=1))
                hhmm = _min_to_hhmm(raw_min)
        else:
            if raw_min < 0:
                cal_day = prev_day
                hhmm = _min_to_hhmm(raw_min + 1440)
            elif raw_min >= 1440:
                cal_day = _fmt_yyyymmdd(_parse_yyyymmdd(trading_day) + timedelta(days=1))
                hhmm = _min_to_hhmm(raw_min - 1440)
            else:
                cal_day = trading_day
                hhmm = _min_to_hhmm(raw_min)
        return cal_day * 10000 + hhmm

    def close_labels_for_trading_day(
        self,
        trading_day: int,
        period: str,
        session_id: str | None = None,
    ) -> list[int]:
        """Return sorted WT bar close labels belonging to ``trading_day``.

        When ``align_by_section=False`` (WT default), bars step cumulatively across
        all trading sections (crossing lunch breaks) and clamp only the final bar to
        session close. When ``align_by_section=True``, stepping resets at each section.
        """
        norm = normalize_period(period)
        if norm == "d1":
            return [int(trading_day)]
        step = int(norm[1:])
        off = self._offset_minutes(session_id)
        sections = self._validated_sections(session_id)
        sec_mins = self._sec_min_list(sections)
        total_mins = sec_mins[-1]
        prev_day = self.prev_trading_day(trading_day) if off > 0 else trading_day

        bar_mins: list[int] = []
        if self.align_by_section:
            prev_end = 0
            for sec_end in sec_mins:
                pos = prev_end + step
                while True:
                    if pos >= sec_end:
                        pos = sec_end
                    bar_mins.append(pos)
                    if pos >= sec_end:
                        break
                    pos += step
                prev_end = sec_end
        else:
            pos = step
            while True:
                if pos >= total_mins:
                    pos = total_mins
                bar_mins.append(pos)
                if pos >= total_mins:
                    break
                pos += step

        return [
            self._minute_to_cal_label(trading_day, prev_day, bm, off, sections)
            for bm in bar_mins
        ]

    def session_close_hhmm(self, session_id: str | None = None) -> int:
        off = self._offset_minutes(session_id)
        sections = self._validated_sections(session_id)
        return _min_to_hhmm(sections[-1][1] - off)

    def _is_trading_day(self, yyyymmdd: int) -> bool:
        if self._td_index is not None:
            return yyyymmdd in self._td_index
        d = _parse_yyyymmdd(yyyymmdd)
        if d.weekday() >= 5:
            return False
        if self._holidays and yyyymmdd in self._holidays:
            return False
        return True

    def prev_trading_day(self, yyyymmdd: int) -> int:
        if self._trading_days is not None and self._td_index is not None:
            if yyyymmdd in self._td_index:
                idx = self._td_index[yyyymmdd]
                if idx > 0:
                    return self._trading_days[idx - 1]
                raise ValueError(f"no trading day before {yyyymmdd} in configured trading_days")
            for d in reversed(self._trading_days):
                if d < yyyymmdd:
                    return d
            raise ValueError(f"{yyyymmdd} is before configured trading_days range [{self._trading_days[0]}..{self._trading_days[-1]}]")
        cur = _parse_yyyymmdd(yyyymmdd) - timedelta(days=1)
        for _ in range(31):
            val = _fmt_yyyymmdd(cur)
            if self._is_trading_day(val):
                return val
            cur -= timedelta(days=1)
        raise ValueError(f"could not resolve trading day prior to {yyyymmdd} within 31 days")

    def next_trading_day(self, yyyymmdd: int) -> int:
        if self._trading_days is not None and self._td_index is not None:
            if yyyymmdd in self._td_index:
                idx = self._td_index[yyyymmdd]
                if idx + 1 < len(self._trading_days):
                    return self._trading_days[idx + 1]
                raise ValueError(f"no trading day after {yyyymmdd} in configured trading_days")
            for d in self._trading_days:
                if d > yyyymmdd:
                    return d
            raise ValueError(f"{yyyymmdd} is after configured trading_days range [{self._trading_days[0]}..{self._trading_days[-1]}]")
        cur = _parse_yyyymmdd(yyyymmdd) + timedelta(days=1)
        for _ in range(31):
            val = _fmt_yyyymmdd(cur)
            if self._is_trading_day(val):
                return val
            cur += timedelta(days=1)
        raise ValueError(f"could not resolve trading day after {yyyymmdd} within 31 days")

    def trading_day_for_clock(self, cur_date: int, cur_time: int, session_id: str | None = None) -> int:
        off = self._offset_minutes(session_id)
        if off > 0:
            cur_min = _hhmm_to_min(cur_time)
            if cur_min >= 1440 - off:
                return self.next_trading_day(cur_date)
            # Post-midnight portion of an overnight session (e.g. Saturday 00:30 or weekday 00:30).
            if not self._is_trading_day(cur_date):
                return self.next_trading_day(cur_date)
            sections = self._validated_sections(session_id)
            off_cur = _hhmm_to_min(self._wt_offset_time(cur_time, off, align_left=True))
            for s_off, e_off, _, _, is_night in sections:
                if is_night and s_off <= off_cur <= e_off:
                    return cur_date
        return int(cur_date)

    def expected_closed_for_turn(
        self,
        period: str,
        cur_date: int,
        cur_time: int,
        *,
        session_id: str | None = None,
    ) -> int:
        """Return the latest FULLY CLOSED bar label ``<= (cur_date, cur_time)``.

        Slower periods inherit the previous completed bar (e.g. at ``m5`` turn ``09:40``,
        ``m15`` returns the previous trading day's ``15:00`` bar, never the forming
        ``09:45`` bar; at ``14:55``, ``d1`` returns the previous trading day).
        """
        norm = normalize_period(period)
        tday = self.trading_day_for_clock(cur_date, cur_time, session_id)
        if norm == "d1":
            close_hhmm = self.session_close_hhmm(session_id)
            off = self._offset_minutes(session_id)
            # Only treat cur_time == 0 as a closed daily schedule turn on daytime sessions
            # (offset == 0). On overnight sessions (offset > 0), 00:00 is an active intraday minute.
            if cur_time == 0 and off == 0 and self._is_trading_day(cur_date):
                return int(cur_date)
            if cur_date == tday and cur_time >= close_hhmm and self._is_trading_day(tday):
                return tday
            return self.prev_trading_day(tday)

        cutoff = int(cur_date) * 10000 + int(cur_time)
        candidates = self.close_labels_for_trading_day(tday, norm, session_id)
        closed = [lbl for lbl in candidates if lbl <= cutoff]
        if closed:
            return closed[-1]
        prev_td = self.prev_trading_day(tday)
        prev_labels = self.close_labels_for_trading_day(prev_td, norm, session_id)
        return prev_labels[-1]

    def next_expected_close(
        self,
        last_close: int,
        period: str,
        *,
        session_id: str | None = None,
    ) -> int | None:
        """Return the immediately following expected bar label for gap detection."""
        norm = normalize_period(period)
        if norm == "d1":
            return self.next_trading_day(last_close)
        cur_date = last_close // 10000
        cur_time = last_close % 10000
        tday = self.trading_day_for_clock(cur_date, cur_time, session_id)
        labels = self.close_labels_for_trading_day(tday, norm, session_id)
        for lbl in labels:
            if lbl > last_close:
                return lbl
        nxt_td = self.next_trading_day(tday)
        nxt_labels = self.close_labels_for_trading_day(nxt_td, norm, session_id)
        return nxt_labels[0] if nxt_labels else None

    def expected_slots_between(
        self,
        after_close: int,
        up_to_close: int,
        period: str,
        *,
        session_id: str | None = None,
        max_slots: int = 2000,
    ) -> list[int]:
        """Return expected bar close labels strictly in ``(after_close, up_to_close]`` for ``m<N>`` and ``d1``."""
        norm = normalize_period(period)
        if after_close >= up_to_close:
            return []
        slots: list[int] = []
        cur = after_close
        for _ in range(max_slots):
            if cur >= up_to_close:
                break
            nxt = self.next_expected_close(cur, norm, session_id=session_id)
            if nxt is None or nxt > up_to_close:
                break
            slots.append(nxt)
            cur = nxt
        return slots


def _load_talib_stream():
    try:
        import numpy as np
        import talib
        from talib import stream
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "TA-Lib >= 0.8.4 (with stateful talib.stream) and numpy are required for ctx.indicators; "
            "install via: pip install TA-Lib==0.8.4 numpy==2.2.6"
        ) from exc

    return np, talib, stream


_BAR_FIELD_EXTRACTORS: dict[str, Callable[[BarValue], float]] = {
    "open": lambda b: b.open,
    "high": lambda b: b.high,
    "low": lambda b: b.low,
    "close": lambda b: b.close,
    "volume": lambda b: b.volume,
    "settle": lambda b: b.settle,
    "hold": lambda b: b.hold,
    "hl2": lambda b: (b.high + b.low) * 0.5,
    "hlc3": lambda b: (b.high + b.low + b.close) / 3.0,
    "ohlc4": lambda b: (b.open + b.high + b.low + b.close) * 0.25,
}


def _extract_bar_field(bar: BarValue, field: str) -> float:
    return float(_BAR_FIELD_EXTRACTORS[field](bar))


@dataclass(frozen=True)
class _IndSpec:
    kind: str  # "sma" | "ema" | "macd" | "talib_single" | "talib_multi"
    name: str
    func_name: str
    input_fields: tuple[str, ...]
    output_names: tuple[str, ...]
    kw_params: tuple[tuple[str, Any], ...]
    min_bars: int


class _IndicatorSlot:
    """Wraps one stateful TA-Lib 0.8.4 stream handle with short-history buffering."""

    def __init__(self, spec: _IndSpec):
        self.spec = spec
        self._bufs: tuple[deque[float], ...] = tuple(
            deque(maxlen=spec.min_bars) for _ in spec.input_fields
        )
        self._handle: Any = None
        self._last_value: Any = None
        self._non_finite_turn: bool = False

    @property
    def ready(self) -> bool:
        return self._handle is not None and not self._non_finite_turn and self.snapshot().ready

    def reset(self) -> None:
        for buf in self._bufs:
            buf.clear()
        self._handle = None
        self._last_value = None
        self._non_finite_turn = False

    def push_bar(self, bar: BarValue) -> Any:
        np, _talib, stream = _load_talib_stream()
        vals = tuple(_extract_bar_field(bar, f) for f in self.spec.input_fields)
        if not all(math.isfinite(v) for v in vals):
            # Never poison C stateful handles or warmup buffers with NaN/Inf.
            self._non_finite_turn = True
            return None
        self._non_finite_turn = False
        if self._handle is not None:
            val = self._handle.update(*vals)
            self._last_value = val
            return val
        for buf, v in zip(self._bufs, vals):
            buf.append(v)
        if len(self._bufs[0]) < self.spec.min_bars:
            return None
        arrs = [np.asarray(buf, dtype=np.float64) for buf in self._bufs]
        cls = getattr(stream, self.spec.func_name)
        try:
            self._handle = cls(*arrs, **dict(self.spec.kw_params))
        except Exception as exc:
            # TA-Lib 0.8.4 raises InsufficientHistory when leading NaNs reduce usable bars.
            if type(exc).__name__ == "InsufficientHistory":
                self._handle = None
                self._last_value = None
                return None
            raise
        for buf in self._bufs:
            buf.clear()
        self._last_value = self._handle.value
        return self._last_value

    def push_close(self, close: float) -> Any:
        return self.push_bar(
            BarValue(
                date=0,
                raw_time=0,
                close_time=0,
                open=close,
                high=close,
                low=close,
                close=close,
            )
        )

    def snapshot(self) -> ValueSnapshot | MACDResult | MultiValueSnapshot:
        if self.spec.kind == "macd":
            if self._non_finite_turn or self._handle is None or self._last_value is None:
                return MACDResult(dif=math.nan, signal=math.nan, hist=math.nan, ready=False)
            dif, sig, hist = (float(x) for x in self._last_value)
            ready = math.isfinite(dif) and math.isfinite(sig) and math.isfinite(hist)
            if not ready:
                return MACDResult(dif=math.nan, signal=math.nan, hist=math.nan, ready=False)
            return MACDResult(dif=dif, signal=sig, hist=hist, ready=True)
        if self.spec.kind == "talib_multi":
            if self._non_finite_turn or self._handle is None or self._last_value is None:
                empty = MappingProxyType({k: math.nan for k in self.spec.output_names})
                return MultiValueSnapshot(fields=empty, ready=False)
            raw_vals = tuple(float(x) for x in self._last_value)
            ready = len(raw_vals) == len(self.spec.output_names) and all(
                math.isfinite(v) for v in raw_vals
            )
            if not ready:
                empty = MappingProxyType({k: math.nan for k in self.spec.output_names})
                return MultiValueSnapshot(fields=empty, ready=False)
            return MultiValueSnapshot(
                fields=MappingProxyType(dict(zip(self.spec.output_names, raw_vals))),
                ready=True,
            )
        if self._non_finite_turn or self._handle is None or self._last_value is None:
            return ValueSnapshot(value=math.nan, ready=False)
        val = float(self._last_value)
        if not math.isfinite(val):
            return ValueSnapshot(value=math.nan, ready=False)
        return ValueSnapshot(value=val, ready=True)


class _SeriesState:
    def __init__(
        self,
        key: SeriesKey,
        *,
        warmup_bars: int,
        is_main: bool,
        required: bool,
        session_id: str | None,
        allow_sparse_bars: bool = False,
    ):
        self.key = key
        self.warmup_bars = int(warmup_bars)
        self.is_main = bool(is_main)
        self.required = bool(required)
        self.session_id = session_id
        self.allow_sparse_bars = bool(allow_sparse_bars)
        self.specs: dict[str, _IndSpec] = {}
        self.slots: dict[str, _IndicatorSlot] = {}
        self.has_last = False
        self.last_close = 0
        self.last_bar: BarValue | None = None
        self.last_snapshot: IndicatorSnapshot | None = None
        self.staged: dict[int, BarValue] = {}
        self.warmed = False
        self.last_failed_expected: int | None = None
        self.needs_qfq_verify: bool = False

    def init_slots(self) -> None:
        self.slots = {name: _IndicatorSlot(spec) for name, spec in self.specs.items()}

    def reset(self) -> None:
        for slot in self.slots.values():
            slot.reset()
        self.has_last = False
        self.last_close = 0
        self.last_bar = None
        self.last_snapshot = None
        self.staged.clear()
        self.warmed = False
        self.last_failed_expected = None
        self.needs_qfq_verify = False


class SeriesHandle:
    """Per-series binding handle allowing identical indicator names across series."""

    def __init__(self, chain: "IndicatorChain", key: SeriesKey):
        self._chain = chain
        self.key = key

    def bind_sma(self, name: str, window: int) -> "SeriesHandle":
        self._chain.bind_sma(name, window, series=self.key)
        return self

    def bind_ema(self, name: str, window: int) -> "SeriesHandle":
        self._chain.bind_ema(name, window, series=self.key)
        return self

    def bind_macd(self, name: str, fast: int = 12, slow: int = 26, signal: int = 9) -> "SeriesHandle":
        self._chain.bind_macd(name, fast, slow, signal, series=self.key)
        return self

    def bind_talib(
        self,
        name: str,
        func_name: str,
        *,
        price: str | None = None,
        **params: Any,
    ) -> "SeriesHandle":
        self._chain.bind_talib(name, func_name, price=price, series=self.key, **params)
        return self


class IndicatorChain:
    """Synchronized TA-Lib 0.8.4 stateful stream indicator chain isolated per SeriesKey."""

    def __init__(
        self,
        *,
        resolver: SessionCloseResolver | None = None,
        on_register_main: Callable[[SeriesKey, int], None] | None = None,
        on_register_series: Callable[[SeriesKey, int, bool], None] | None = None,
        resolve_session_id: Callable[[SeriesKey], str | None] | None = None,
        max_backfill_bars: int = 512,
        max_staged_bars: int = 64,
        dedup_failed_backfill: bool = False,
        verify_qfq_across_sessions: bool = True,
    ):
        self._resolver = resolver or SessionCloseResolver()
        self._on_register_main = on_register_main
        self._on_register_series = on_register_series
        self._resolve_session_id = resolve_session_id
        self._max_backfill_bars = max(16, int(max_backfill_bars))
        self._max_staged_bars = max(1, int(max_staged_bars))
        self._dedup_failed_backfill = bool(dedup_failed_backfill)
        self._verify_qfq_across_sessions = bool(verify_qfq_across_sessions)
        self._frozen = False
        self._series: dict[SeriesKey, _SeriesState] = {}
        self._frozen_view: Mapping[SeriesKey, IndicatorSnapshot] | None = None
        self.stats = IndicatorStats()

    @property
    def is_frozen(self) -> bool:
        return self._frozen

    @property
    def main_key(self) -> SeriesKey | None:
        for st in self._series.values():
            if st.is_main:
                return st.key
        return None

    def series_keys(self) -> list[SeriesKey]:
        return list(self._series.keys())

    def register_series(
        self,
        std_code: str,
        period: str,
        warmup_bars: int | None = None,
        *,
        is_main: bool = False,
        required: bool = True,
        session_id: str | None = None,
        allow_sparse_bars: bool = False,
    ) -> SeriesHandle:
        if self._frozen:
            raise IndicatorChainFrozenError("indicator chain is frozen; register series before warmup")
        key = SeriesKey.make(std_code, period)
        if key in self._series:
            raise ValueError(f"series already registered: {key}")
        if is_main and self.main_key is not None:
            raise ValueError(f"main series already registered: {self.main_key}")
        default_warmup = 64
        wb = int(warmup_bars) if warmup_bars is not None else default_warmup
        if wb < 1:
            raise ValueError(f"warmup_bars must be >= 1, got {warmup_bars}")
        resolved_sid = session_id
        if resolved_sid is None and self._resolve_session_id is not None:
            resolved_sid = self._resolve_session_id(key)
        st = _SeriesState(
            key,
            warmup_bars=wb,
            is_main=is_main,
            required=required,
            session_id=resolved_sid,
            allow_sparse_bars=allow_sparse_bars,
        )
        self._series[key] = st
        if is_main and self._on_register_main is not None:
            self._on_register_main(key, wb)
        if self._on_register_series is not None:
            self._on_register_series(key, wb, is_main)
        return SeriesHandle(self, key)

    def _drop_from_frozen_view(self, sk: SeriesKey) -> None:
        if self._frozen_view is not None and sk in self._frozen_view:
            self._frozen_view = MappingProxyType(
                {k: v for k, v in self._frozen_view.items() if k != sk}
            )

    def unregister_series(self, key: SeriesKey | str) -> None:
        sk = self._resolve_key(key)
        st = self._series.pop(sk, None)
        if st is not None:
            st.reset()
        self._drop_from_frozen_view(sk)

    def reset_series(self, key: SeriesKey | str) -> None:
        sk = self._resolve_key(key)
        st = self._series.get(sk)
        if st is not None:
            st.reset()
            st.init_slots()
        self._drop_from_frozen_view(sk)

    def release(self) -> None:
        """Release all stream handles at final run shutdown (NOT on session_end)."""
        for st in self._series.values():
            st.reset()
        self._series.clear()
        self._frozen_view = None

    def mark_session_begin(self) -> None:
        """Mark QFQ series for anchor verification on the next turn after a session transition."""
        for key, st in self._series.items():
            if key.adjustment == "qfq" and st.has_last:
                st.needs_qfq_verify = True

    def _add_spec(self, spec: _IndSpec, series: SeriesKey | None) -> None:
        if self._frozen:
            raise IndicatorChainFrozenError(f"indicator chain is frozen; cannot bind {spec.name!r}")
        if series is None:
            raise ValueError("series is required; bind via register_series(...).bind_*()")
        st = self._series.get(series)
        if st is None:
            raise KeyError(f"series not registered: {series}")
        if spec.name in st.specs:
            raise ValueError(f"duplicate indicator name {spec.name!r} on {series}")
        st.specs[spec.name] = spec

    def bind_sma(self, name: str, window: int, *, series: SeriesKey | None = None) -> None:
        if not name or window < 2:
            raise ValueError(f"invalid SMA binding name={name!r} window={window} (requires >= 2)")
        w = int(window)
        self._add_spec(
            _IndSpec(
                kind="sma",
                name=name,
                func_name="SMA",
                input_fields=("close",),
                output_names=("real",),
                kw_params=(("timeperiod", w),),
                min_bars=w,
            ),
            series,
        )

    def bind_ema(self, name: str, window: int, *, series: SeriesKey | None = None) -> None:
        if not name or window < 2:
            raise ValueError(f"invalid EMA binding name={name!r} window={window} (requires >= 2)")
        w = int(window)
        self._add_spec(
            _IndSpec(
                kind="ema",
                name=name,
                func_name="EMA",
                input_fields=("close",),
                output_names=("real",),
                kw_params=(("timeperiod", w),),
                min_bars=w,
            ),
            series,
        )

    def bind_macd(
        self,
        name: str,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        *,
        series: SeriesKey | None = None,
    ) -> None:
        if not name or fast < 2 or slow < 2 or signal < 1 or fast >= slow:
            raise ValueError(f"invalid MACD binding name={name!r} ({fast},{slow},{signal}) (requires fast>=2, slow>=2, signal>=1, fast<slow)")
        f, s, g = int(fast), int(slow), int(signal)
        self._add_spec(
            _IndSpec(
                kind="macd",
                name=name,
                func_name="MACD",
                input_fields=("close",),
                output_names=("macd", "macdsignal", "macdhist"),
                kw_params=(("fastperiod", f), ("slowperiod", s), ("signalperiod", g)),
                # Empirically verified on TA-Lib 0.8.4: MACD(f, s, g) needs slow + signal - 1 bars.
                min_bars=s + g - 1,
            ),
            series,
        )

    def bind_talib(
        self,
        name: str,
        func_name: str,
        *,
        price: str | None = None,
        series: SeriesKey | None = None,
        **params: Any,
    ) -> None:
        """Bind any single-series stateful ``talib.stream`` indicator onto ``series``."""
        if self._frozen:
            raise IndicatorChainFrozenError(f"indicator chain is frozen; cannot bind {name!r}")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"invalid indicator name: {name!r}")
        if series is None:
            raise ValueError("series is required; bind via register_series(...).bind_*()")
        st = self._series.get(series)
        if st is None:
            raise KeyError(f"series not registered: {series}")
        if name in st.specs:
            raise ValueError(f"duplicate indicator name {name!r} on {series}")
        if not isinstance(func_name, str) or not func_name.strip():
            raise ValueError(f"invalid TA-Lib function name: {func_name!r}")
        fn_upper = func_name.strip().upper()

        _np, _talib, stream = _load_talib_stream()
        from talib import abstract

        if fn_upper not in set(_talib.get_functions()):
            raise ValueError(f"unsupported TA-Lib stream function: {func_name!r}")
        cls = getattr(stream, fn_upper, None)
        if cls is None:
            raise ValueError(f"unsupported TA-Lib stream function: {func_name!r}")
        if not (isinstance(cls, type) and hasattr(cls, "update")):
            ver = getattr(_talib, "__version__", "unknown")
            raise RuntimeError(
                f"TA-Lib >= 0.8.4 stateful stream API (class with .update()) is required for {fn_upper}, "
                f"but installed TA-Lib {ver!r} does not expose a stateful stream class"
            )
        try:
            afn = abstract.Function(fn_upper)
        except Exception as exc:
            raise ValueError(f"unsupported TA-Lib abstract function {func_name!r}: {exc}") from exc

        allowed_params = set(afn.parameters)
        unknown = sorted(set(params) - allowed_params)
        if unknown:
            raise ValueError(f"unknown parameter(s) for {fn_upper}: {unknown}")
        for pk, pv in params.items():
            if isinstance(pv, bool):
                raise ValueError(f"boolean parameter {pk!r}={pv!r} is not allowed for {fn_upper}")
            if isinstance(pv, float) and not math.isfinite(pv):
                raise ValueError(f"non-finite float parameter {pk!r}={pv!r} is not allowed for {fn_upper}")
            if "period" in pk.lower() and isinstance(pv, (int, float)) and pv < 1:
                raise ValueError(f"period parameter {pk!r} must be >= 1 for {fn_upper}, got {pv!r}")
        if params:
            try:
                afn.set_parameters(dict(params))
            except (TypeError, ValueError, RuntimeError) as exc:
                raise ValueError(f"invalid parameters for {fn_upper}: {exc}") from exc
        eff_params = afn.parameters
        if "fastperiod" in eff_params and "slowperiod" in eff_params:
            if eff_params["fastperiod"] >= eff_params["slowperiod"]:
                raise ValueError(
                    f"fastperiod ({eff_params['fastperiod']}) must be < slowperiod ({eff_params['slowperiod']}) for {fn_upper}"
                )
        try:
            lookback = int(afn.lookback)
        except (TypeError, ValueError, RuntimeError) as exc:
            raise ValueError(f"invalid parameters for {fn_upper}: {exc}") from exc
        if lookback < 0:
            raise ValueError(f"invalid parameters for {fn_upper}: lookback={lookback} < 0")

        info = afn.info
        in_names = info.get("input_names") or {}
        if not set(in_names.keys()) <= {"price", "prices"}:
            raise ValueError(
                f"TA-Lib function {fn_upper} requires unsupported multi-series/dynamic inputs: "
                f"{dict(in_names)}"
            )
        input_fields: list[str] = []
        for val in in_names.values():
            if isinstance(val, (list, tuple)):
                input_fields.extend(str(x).lower() for x in val)
            else:
                input_fields.append(str(val).lower())
        if not input_fields:
            raise ValueError(f"TA-Lib function {fn_upper} has no input fields")

        if price is not None:
            if not isinstance(price, str):
                raise ValueError(f"price override must be a string, got {type(price).__name__}")
            if len(input_fields) != 1:
                raise ValueError(
                    f"price override is only valid for single-input functions; "
                    f"{fn_upper} requires {input_fields}"
                )
            p_norm = price.strip().lower()
            if p_norm not in _BAR_FIELD_EXTRACTORS:
                raise ValueError(
                    f"unsupported price field {price!r}; supported: {sorted(_BAR_FIELD_EXTRACTORS)}"
                )
            input_fields = [p_norm]

        unsupported = [f for f in input_fields if f not in _BAR_FIELD_EXTRACTORS]
        if unsupported:
            raise ValueError(
                f"TA-Lib function {fn_upper} requires unsupported bar field(s): {unsupported}"
            )

        output_names = tuple(str(x) for x in (info.get("output_names") or ()))
        if not output_names:
            raise ValueError(f"TA-Lib function {fn_upper} has no output fields")

        min_bars = lookback + 1
        kind = "talib_single" if len(output_names) == 1 else "talib_multi"
        self._add_spec(
            _IndSpec(
                kind=kind,
                name=name,
                func_name=fn_upper,
                input_fields=tuple(input_fields),
                output_names=output_names,
                kw_params=tuple(sorted(params.items())),
                min_bars=min_bars,
            ),
            series,
        )

    def freeze(self) -> None:
        if self._frozen:
            return
        if any(st.specs for st in self._series.values()):
            _np, talib_mod, stream = _load_talib_stream()
            sma_cls = getattr(stream, "SMA", None)
            if not (isinstance(sma_cls, type) and hasattr(sma_cls, "update")):
                ver = getattr(talib_mod, "__version__", "unknown")
                raise RuntimeError(
                    f"TA-Lib >= 0.8.4 stateful stream API (class with .update()) is required, "
                    f"but installed TA-Lib {ver!r} only provides scalar stream functions"
                )
        for st in self._series.values():
            st.init_slots()
        self._frozen = True

    def _resolve_key(self, key: SeriesKey | str, period: str | None = None) -> SeriesKey:
        if isinstance(key, SeriesKey):
            return key
        if period is None:
            raise ValueError("period is required when looking up by std_code string")
        return SeriesKey.make(key, period)

    def _make_snapshot(self, st: _SeriesState, bar: BarValue, *, aligned: bool = True) -> IndicatorSnapshot:
        smas: dict[str, ValueSnapshot] = {}
        emas: dict[str, ValueSnapshot] = {}
        macds: dict[str, MACDResult] = {}
        values: dict[str, ValueSnapshot] = {}
        multi: dict[str, MultiValueSnapshot] = {}
        all_ready = bool(st.slots)
        for name, slot in st.slots.items():
            snap = slot.snapshot()
            kind = slot.spec.kind
            if kind == "sma":
                smas[name] = snap  # type: ignore[assignment]
                values[name] = snap  # type: ignore[assignment]
            elif kind == "ema":
                emas[name] = snap  # type: ignore[assignment]
                values[name] = snap  # type: ignore[assignment]
            elif kind == "macd":
                macds[name] = snap  # type: ignore[assignment]
            elif kind == "talib_single":
                values[name] = snap  # type: ignore[assignment]
            else:
                multi[name] = snap  # type: ignore[assignment]
            if not snap.ready:
                all_ready = False
        return IndicatorSnapshot(
            key=st.key,
            bar=bar,
            close_time=bar.close_time,
            sma=MappingProxyType(smas),
            ema=MappingProxyType(emas),
            macd=MappingProxyType(macds),
            all_ready=all_ready,
            aligned=aligned,
            values=MappingProxyType(values),
            multi=MappingProxyType(multi),
        )

    def _commit_bar(self, st: _SeriesState, bar: BarValue) -> IndicatorSnapshot:
        try:
            for slot in st.slots.values():
                slot.push_bar(bar)
        except Exception:
            # Never leave cross-slot state half-updated on unexpected native failure.
            st.reset()
            st.init_slots()
            raise
        snap = self._make_snapshot(st, bar, aligned=True)
        st.has_last = True
        st.last_close = bar.close_time
        st.last_bar = bar
        st.last_snapshot = snap
        st.last_failed_expected = None
        for k in [ct for ct in st.staged if ct <= bar.close_time]:
            st.staged.pop(k, None)
        self.stats.accepted += 1
        return snap

    def warmup(
        self,
        key: SeriesKey,
        bars: Any,
        *,
        cutoff: int | None = None,
    ) -> tuple[IndicatorSnapshot | None, bool]:
        self.freeze()
        st = self._series.get(key)
        if st is None:
            raise KeyError(f"series not registered: {key}")
        values = extract_bars(key.period, bars)
        for a, b in zip(values, values[1:]):
            if b.close_time <= a.close_time:
                raise NonMonotonicBarError(
                    f"non-monotonic bars in {key}: {a.close_time} >= {b.close_time}"
                )
        if cutoff is not None:
            values = [b for b in values if b.close_time <= cutoff]
        if not st.allow_sparse_bars and len(values) > 1:
            want_init = self._resolver.expected_slots_between(
                values[0].close_time,
                values[-1].close_time,
                key.period,
                session_id=st.session_id,
                max_slots=max(len(values), self._max_backfill_bars) + 1,
            )
            if [b.close_time for b in values[1:]] != want_init:
                st.reset()
                st.init_slots()
                st.warmed = False
                return None, False
        st.reset()
        st.init_slots()
        last_snap: IndicatorSnapshot | None = None
        for b in values:
            last_snap = self._commit_bar(st, b)
        st.warmed = last_snap is not None
        return last_snap, (last_snap is not None)

    def on_bar(
        self,
        std_code: str,
        period: str,
        raw_bar: Any,
        *,
        cutoff: int | None = None,
    ) -> tuple[IndicatorSnapshot | None, BarStatus]:
        self.freeze()
        try:
            key = SeriesKey.make(std_code, period)
        except ValueError:
            return None, BarStatus.LATE
        st = self._series.get(key)
        if st is None:
            return None, BarStatus.LATE
        bar = _coerce_bar_value(key.period, raw_bar)

        if cutoff is not None and bar.close_time > cutoff:
            self.stats.future_rejected += 1
            return st.last_snapshot, BarStatus.FUTURE_REJECTED

        if st.has_last:
            if bar.close_time == st.last_close:
                if st.last_bar is not None and bar.conflicts_with(st.last_bar):
                    self.stats.conflicts += 1
                    raise BarConflictError(f"conflicting duplicate bar for {key} @ {bar.close_time}")
                self.stats.duplicates += 1
                return st.last_snapshot, BarStatus.DUPLICATE
            if bar.close_time < st.last_close:
                self.stats.late_dropped += 1
                return st.last_snapshot, BarStatus.LATE

            if self._verify_qfq_across_sessions and key.adjustment == "qfq" and (
                st.needs_qfq_verify
                or (st.last_bar is not None and bar.date > st.last_bar.date)
            ):
                st.needs_qfq_verify = True
                for k in [ct for ct in st.staged if ct <= st.last_close]:
                    st.staged.pop(k, None)
                existing = st.staged.get(bar.close_time)
                if existing is not None:
                    if existing.conflicts_with(bar):
                        self.stats.conflicts += 1
                        raise BarConflictError(f"conflicting staged bar for {key} @ {bar.close_time}")
                    self.stats.duplicates += 1
                    return st.last_snapshot, BarStatus.DUPLICATE
                if len(st.staged) >= self._max_staged_bars:
                    furthest_ct = max(st.staged)
                    if bar.close_time > furthest_ct:
                        self.stats.staged_evicted += 1
                        return st.last_snapshot, BarStatus.STAGED_GAP
                    st.staged.pop(furthest_ct, None)
                    self.stats.staged_evicted += 1
                st.staged[bar.close_time] = bar
                self.stats.staged_gaps += 1
                return st.last_snapshot, BarStatus.STAGED_GAP

            if not st.allow_sparse_bars:
                nxt = self._resolver.next_expected_close(
                    st.last_close, key.period, session_id=st.session_id
                )
                if nxt is not None and bar.close_time > nxt:
                    for k in [ct for ct in st.staged if ct <= st.last_close]:
                        st.staged.pop(k, None)
                    existing = st.staged.get(bar.close_time)
                    if existing is not None:
                        if existing.conflicts_with(bar):
                            self.stats.conflicts += 1
                            raise BarConflictError(f"conflicting staged bar for {key} @ {bar.close_time}")
                        self.stats.duplicates += 1
                        return st.last_snapshot, BarStatus.DUPLICATE
                    if len(st.staged) >= self._max_staged_bars:
                        # Evict the furthest future bar so bars closest to last_close remain
                        # available for contiguous draining once the missing slot arrives.
                        furthest_ct = max(st.staged)
                        if bar.close_time > furthest_ct:
                            self.stats.staged_evicted += 1
                            return st.last_snapshot, BarStatus.STAGED_GAP
                        st.staged.pop(furthest_ct, None)
                        self.stats.staged_evicted += 1
                    st.staged[bar.close_time] = bar
                    self.stats.staged_gaps += 1
                    return st.last_snapshot, BarStatus.STAGED_GAP

        snap = self._commit_bar(st, bar)
        # Drain any immediately contiguous staged bars strictly within cutoff.
        while st.staged:
            nxt = self._resolver.next_expected_close(
                st.last_close, key.period, session_id=st.session_id
            )
            if nxt is None or nxt not in st.staged:
                break
            if cutoff is not None and nxt > cutoff:
                break
            staged_bar = st.staged.pop(nxt)
            snap = self._commit_bar(st, staged_bar)
        return snap, BarStatus.ACCEPTED

    def _backfill_limit(self, st: _SeriesState, expected: int | None = None) -> int:
        max_min = max((sp.min_bars for sp in st.specs.values()), default=1)
        needed = max(st.warmup_bars, max_min)
        # During initial warmup (no anchor yet), honor the exact configured warmup_bars
        # without inflating above available online history.
        if not st.has_last:
            return needed
        if expected is not None and expected > st.last_close:
            slots = self._resolver.expected_slots_between(
                st.last_close,
                expected,
                st.key.period,
                session_id=st.session_id,
                max_slots=self._max_backfill_bars,
            )
            gap_needed = len(slots) + 2
            if gap_needed > needed:
                needed = gap_needed
        return min(self._max_backfill_bars, needed)

    def _contiguous_tail(
        self,
        bars: list[BarValue],
        period: str,
        session_id: str | None,
    ) -> list[BarValue]:
        """Return the longest contiguous suffix of ``bars`` ending at ``bars[-1]``."""
        if len(bars) <= 1:
            return list(bars)
        start = len(bars) - 1
        while start > 0:
            nxt = self._resolver.next_expected_close(
                bars[start - 1].close_time, period, session_id=session_id
            )
            if nxt != bars[start].close_time:
                break
            start -= 1
        return bars[start:]

    def sync_before_calculate(
        self,
        cur_date: int,
        cur_time: int,
        get_bars_fn: Callable[[str, str, int, bool], Any],
    ) -> tuple[bool, dict[SeriesKey, IndicatorSnapshot]]:
        """Align every registered series to its latest fully closed bar before ``on_calculate``.

        Returns ``(all_required_aligned, frozen_view)``. Never fabricates fake bars.
        """
        self.freeze()
        all_required_ok = True
        view: dict[SeriesKey, IndicatorSnapshot] = {}

        for key, st in self._series.items():
            expected = self._resolver.expected_closed_for_turn(
                key.period, cur_date, cur_time, session_id=st.session_id
            )
            if st.has_last and st.last_close > expected:
                self.stats.future_rejected += 1
                if st.required:
                    all_required_ok = False
                # Never expose a future snapshot beyond expected close.
                continue

            needs_sync = (
                (not st.has_last)
                or (st.last_close < expected)
                or bool(st.staged)
                or st.needs_qfq_verify
            )
            aligned = (
                st.has_last
                and st.last_close == expected
                and not st.staged
                and not st.needs_qfq_verify
            )

            if needs_sync:
                # First try draining contiguous staged bars strictly <= expected
                # (only when QFQ anchor verification is not pending).
                if not st.needs_qfq_verify:
                    while st.has_last and st.staged:
                        nxt = self._resolver.next_expected_close(
                            st.last_close, key.period, session_id=st.session_id
                        )
                        if nxt is None or nxt > expected or nxt not in st.staged:
                            break
                        self._commit_bar(st, st.staged.pop(nxt))

                if (not st.has_last) or (st.last_close < expected) or st.needs_qfq_verify:
                    if self._dedup_failed_backfill and st.last_failed_expected == expected and not st.needs_qfq_verify:
                        self.stats.missing_skipped += 1
                        aligned = False
                    else:
                        self.stats.backfill_attempts += 1
                        limit = self._backfill_limit(st, expected)
                        raw = get_bars_fn(key.wt_code, key.period, limit, st.is_main)
                        fetched = extract_bars(key.period, raw)
                        for a, b in zip(fetched, fetched[1:]):
                            if b.close_time <= a.close_time:
                                raise NonMonotonicBarError(
                                    f"non-monotonic backfill bars in {key}: {a.close_time} >= {b.close_time}"
                                )
                        closed = [b for b in fetched if b.close_time <= expected]

                        # Verify conflicts against committed anchor and any staged bars.
                        # For QFQ ("-"), ex-dividend / roll-over rescales historical prices
                        # across sessions; detect anchor rescale and cleanly re-warmup instead
                        # of mixing incompatible price scales.
                        qfq_rescaled = False
                        anchor_verified = False
                        for b in closed:
                            if st.has_last and b.close_time == st.last_close and st.last_bar is not None:
                                if b.conflicts_with(st.last_bar):
                                    if key.adjustment == "qfq":
                                        qfq_rescaled = True
                                        break
                                    self.stats.conflicts += 1
                                    raise BarConflictError(
                                        f"backfill conflicts with committed bar {key} @ {b.close_time}"
                                    )
                                anchor_verified = True
                            if b.close_time in st.staged and b.conflicts_with(st.staged[b.close_time]):
                                if key.adjustment == "qfq":
                                    qfq_rescaled = True
                                    break
                                self.stats.conflicts += 1
                                raise BarConflictError(
                                    f"backfill conflicts with staged bar {key} @ {b.close_time}"
                                )

                        if qfq_rescaled:
                            st.reset()
                            st.init_slots()

                        if not closed:
                            self.stats.missing_skipped += 1
                            st.last_failed_expected = expected
                            aligned = False
                        elif not st.has_last:
                            # Initial warmup via backfill (or post-QFQ-rescale re-warmup).
                            max_min = max((sp.min_bars for sp in st.specs.values()), default=1)
                            tail = (
                                closed
                                if st.allow_sparse_bars
                                else self._contiguous_tail(closed, key.period, st.session_id)
                            )
                            if (
                                closed[-1].close_time == expected
                                and tail
                                and tail[-1].close_time == expected
                                and (len(tail) == len(closed) or len(tail) >= max_min)
                            ):
                                for b in tail:
                                    self._commit_bar(st, b)
                                st.warmed = True
                                st.needs_qfq_verify = False
                                st.last_failed_expected = None
                                self.stats.backfill_hits += 1
                                self.stats.backfill_bars_replayed += len(tail)
                                aligned = True
                            else:
                                self.stats.missing_skipped += 1
                                st.last_failed_expected = expected
                                aligned = False
                        else:
                            if st.needs_qfq_verify and anchor_verified:
                                st.needs_qfq_verify = False
                            anchor_covered = closed[0].close_time <= st.last_close
                            reached = closed[-1].close_time == expected
                            missing = [b for b in closed if b.close_time > st.last_close]
                            continuous = True
                            if not st.allow_sparse_bars:
                                want_slots = self._resolver.expected_slots_between(
                                    st.last_close,
                                    expected,
                                    key.period,
                                    session_id=st.session_id,
                                    max_slots=self._max_backfill_bars + 1,
                                )
                                got_slots = [b.close_time for b in missing]
                                continuous = (got_slots == want_slots)

                            if anchor_covered and reached and continuous and not st.needs_qfq_verify:
                                for b in missing:
                                    self._commit_bar(st, b)
                                st.last_failed_expected = None
                                self.stats.backfill_hits += 1
                                self.stats.backfill_bars_replayed += len(missing)
                                aligned = True
                            elif anchor_verified and not st.needs_qfq_verify and st.staged:
                                # Anchor matched; drain any contiguous staged bars <= expected.
                                while st.has_last and st.staged:
                                    nxt = self._resolver.next_expected_close(
                                        st.last_close, key.period, session_id=st.session_id
                                    )
                                    if nxt is None or nxt > expected or nxt not in st.staged:
                                        break
                                    self._commit_bar(st, st.staged.pop(nxt))
                                if st.last_close == expected:
                                    st.last_failed_expected = None
                                    aligned = True
                                else:
                                    self.stats.missing_skipped += 1
                                    st.last_failed_expected = expected
                                    aligned = False
                            else:
                                max_min = max((sp.min_bars for sp in st.specs.values()), default=1)
                                tail = (
                                    closed
                                    if st.allow_sparse_bars
                                    else self._contiguous_tail(closed, key.period, st.session_id)
                                )
                                if (
                                    reached
                                    and tail
                                    and len(tail) >= max_min
                                    and tail[-1].close_time == expected
                                ):
                                    st.reset()
                                    st.init_slots()
                                    for b in tail:
                                        self._commit_bar(st, b)
                                    st.warmed = True
                                    st.needs_qfq_verify = False
                                    st.last_failed_expected = None
                                    self.stats.backfill_hits += 1
                                    self.stats.backfill_bars_replayed += len(tail)
                                    aligned = True
                                else:
                                    self.stats.missing_skipped += 1
                                    st.last_failed_expected = expected
                                    aligned = False
                else:
                    st.last_failed_expected = None
                    aligned = (st.has_last and st.last_close == expected and not st.needs_qfq_verify)

            if not aligned and st.required:
                all_required_ok = False

            if st.last_snapshot is not None and st.last_close <= expected:
                if st.last_snapshot.aligned == aligned:
                    view[key] = st.last_snapshot
                else:
                    view[key] = replace(st.last_snapshot, aligned=aligned)

        self._frozen_view = MappingProxyType(view)
        return all_required_ok, view

    def clear_turn_view(self) -> None:
        self._frozen_view = None

    def snapshot(self, std_code: str | SeriesKey, period: str | None = None) -> IndicatorSnapshot | None:
        key = self._resolve_key(std_code, period)
        if self._frozen_view is not None:
            return self._frozen_view.get(key)
        st = self._series.get(key)
        return st.last_snapshot if st is not None else None

    def all_ready(self, keys: Iterable[SeriesKey] | None = None) -> bool:
        target = list(keys) if keys is not None else list(self._series.keys())
        if not target:
            return False
        for k in target:
            snap = self.snapshot(k)
            if snap is None or not snap.all_ready:
                return False
        return True


__all__ = [
    "BarConflictError",
    "BarStatus",
    "BarValue",
    "IndicatorChain",
    "IndicatorChainFrozenError",
    "IndicatorSnapshot",
    "IndicatorStats",
    "MACDResult",
    "MultiValueSnapshot",
    "NonMonotonicBarError",
    "SeriesHandle",
    "SeriesKey",
    "SessionCloseResolver",
    "ValueSnapshot",
    "WT_TIME_BASE",
    "bar_close_time",
    "extract_bars",
    "normalize_period",
    "parse_std_code",
]
