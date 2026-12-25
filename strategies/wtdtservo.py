"""Shared read-only ``WtDtServo`` context adapters and universe loaders.

Intentionally has no top-level ``numpy``, ``pandas``, or ``wtpy`` imports so it
can be imported safely in environments without ``wtpy`` installed.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
from pathlib import Path
from threading import Lock
from typing import Any

from strategies.stdcode import strip_exright_suffix


class WtDtServoContext:
    """Adapter wrapping ``wtpy.WtDtServo`` (eagerly passed or lazily constructed)."""

    def __init__(
        self,
        servo: Any = None,
        *,
        storage_path: str | None = None,
        adjfactor_path: str | None = None,
        commodities_path: str | None = None,
        contracts_path: str | None = None,
        sessions_path: str | None = None,
        holidays_path: str | None = None,
        log_cfg: str | None = None,
        trade_date: int = 0,
        end_time: int = 0,
    ):
        self._servo = servo
        self._lock = Lock()
        self.storage_path = storage_path
        self.adjfactor_path = adjfactor_path
        self.commodities_path = commodities_path
        self.contracts_path = contracts_path
        self.sessions_path = sessions_path
        self.holidays_path = holidays_path
        self.log_cfg = log_cfg
        self.trade_date = int(trade_date)
        self.end_time = int(end_time)

    def _ensure_servo(self) -> Any:
        if self._servo is not None:
            return self._servo
        with self._lock:
            if self._servo is not None:
                return self._servo
            from wtpy import WtDtServo

            servo = WtDtServo(logcfg=self.log_cfg) if self.log_cfg else WtDtServo()
            servo.setBasefiles(
                folder="",
                commfile=self.commodities_path or "",
                contractfile=self.contracts_path or "",
                holidayfile=self.holidays_path or "",
                sessionfile=self.sessions_path or "",
                hotfile="",
            )
            servo.setStorage(
                path=self.storage_path or "./storage/",
                adjfactor=self.adjfactor_path or "adjfactors.json",
            )
            servo.commitConfig()
            self._servo = servo
            return servo

    def stra_get_bars(self, stdCode: str, period: str, count: int):
        servo = self._ensure_servo()
        return servo.get_bars(
            stdCode,
            period,
            dataCount=int(count),
            endTime=int(self.end_time),
        )

    def stra_get_date(self) -> int:
        return int(self.trade_date)

    def clear_cache(self) -> None:
        if self._servo is None:
            return
        fn = getattr(self._servo, "clear_cache", None)
        if callable(fn):
            fn()


class MemoryBarContext:
    """In-memory bar context for unit tests and offline experiments."""

    def __init__(self, bars: Mapping[str, Any] | None = None, trade_date: int = 0):
        self._bars: dict[str, Any] = dict(bars or {})
        self.trade_date = int(trade_date)

    def stra_get_bars(self, stdCode: str, period: str, count: int):
        if count <= 0:
            return []
        data = self._bars.get(stdCode)
        if data is None:
            base = strip_exright_suffix(stdCode)
            data = self._bars.get(base)
        if data is None:
            return None
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
            return data[-int(count) :]
        if hasattr(data, "iloc"):
            return data.iloc[-int(count) :]
        return data

    def stra_get_date(self) -> int:
        return int(self.trade_date)


def _add_codes(target: set[str], value: str | Iterable[str] | None) -> None:
    if value is None:
        return
    if isinstance(value, str):
        for part in value.split(","):
            code = part.strip()
            if code:
                target.add(code)
        return
    for item in value:
        if not item:
            continue
        for part in str(item).split(","):
            code = part.strip()
            if code:
                target.add(code)


def load_universe(
    *,
    codes: str | Iterable[str] | None = None,
    contracts_path: str | Path | None = None,
    universe_file: str | Path | None = None,
) -> list[str]:
    """Load sorted unique standard codes from explicit codes, WT contracts.json, or a text file."""
    result: set[str] = set()
    _add_codes(result, codes)

    if contracts_path:
        raw = json.loads(Path(contracts_path).read_text(encoding="utf-8"))
        if isinstance(raw, Mapping):
            for exchg, items in raw.items():
                if not isinstance(items, Mapping):
                    continue
                for key, info in items.items():
                    if not isinstance(info, Mapping):
                        continue
                    product = str(info.get("product") or "").strip()
                    code = str(info.get("code") or key).strip()
                    ex = str(info.get("exchg") or exchg).strip()
                    if ex and product and code:
                        result.add(f"{ex}.{product}.{code}")

    if universe_file:
        text = Path(universe_file).read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            result.add(stripped)

    return sorted(result)


__all__ = ["MemoryBarContext", "WtDtServoContext", "load_universe"]
