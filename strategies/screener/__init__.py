"""Python Screener Framework.

Auto-registers built-in screeners (``turtle_trade``, ``rps_breakout``, ``ma_volume``,
``high_tight_flag``, ``limit_up_shakeout``, ``uptrend_limit_down``) on import.
"""
from __future__ import annotations

from . import high_tight_flag as _high_tight_flag  # noqa: F401
from . import limit_up_shakeout as _limit_up_shakeout  # noqa: F401
from . import ma_volume as _ma_volume  # noqa: F401
from . import rps_breakout as _rps_breakout  # noqa: F401
from . import turtle_trade as _turtle_trade  # noqa: F401
from . import uptrend_limit_down as _uptrend_limit_down  # noqa: F401
from .core import (
    BarContext,
    Pick,
    Screener,
    extract_bars,
    fetch_bars,
    float_param,
    format_code,
    get,
    int_param,
    list_screeners,
    register,
    run,
    run_pipeline,
)

__all__ = [
    "BarContext",
    "Pick",
    "Screener",
    "extract_bars",
    "fetch_bars",
    "float_param",
    "format_code",
    "get",
    "int_param",
    "list_screeners",
    "register",
    "run",
    "run_pipeline",
]
