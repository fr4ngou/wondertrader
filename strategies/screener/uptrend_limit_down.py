"""Uptrend limit-down screener matching Go ``wtgo/pkg/screener/uptrend_limit_down.go``."""
from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, int_param, register


class UptrendLimitDownScreener:
    """High-volume limit-down bar while prior-day short MA remains above long MA."""

    name = "uptrend_limit_down"
    description = "上升趋势跌停：昨日短期均线>长期均线 + 今日放量跌停"

    def screen(
        self,
        ctx: BarContext,
        universe: Sequence[str],
        *,
        period: str = "d1",
        adjust: str = "hfq",
        exclude_current_day: bool = False,
        params: dict[str, Any] | None = None,
    ) -> list[Pick]:
        short_ma = int_param(params, "short_ma", 20, 2)
        long_ma = int_param(params, "long_ma", 60, 2)
        vol_window = int_param(params, "vol_window", 20, 1)
        limit_down_ratio = float_param(params, "limit_down_ratio", 0.905)
        vol_mult = float_param(params, "vol_mult", 2.0, 0.0)
        req = max(short_ma + 1, long_ma + 1, vol_window)

        picks: list[Pick] = []
        for code in universe:
            bars = fetch_bars(
                ctx,
                code,
                req,
                period=period,
                adjust=adjust,
                exclude_current_day=exclude_current_day,
            )
            if len(bars) < req:
                continue
            prev = bars[-2]
            today = bars[-1]

            prev_ma_short = sum(float(b["close"]) for b in bars[-1 - short_ma : -1]) / short_ma
            prev_ma_long = sum(float(b["close"]) for b in bars[-1 - long_ma : -1]) / long_ma
            today_vol_ma = sum(float(b["volume"]) for b in bars[-vol_window:]) / vol_window

            prev_close = float(prev["close"])
            today_close = float(today["close"])
            today_vol = float(today["volume"])
            if prev_close <= 0 or today_vol_ma <= 0:
                continue

            drop_ratio = today_close / prev_close
            vol_ratio = today_vol / today_vol_ma
            if not (
                math.isfinite(prev_ma_short)
                and math.isfinite(prev_ma_long)
                and math.isfinite(today_vol_ma)
                and math.isfinite(drop_ratio)
                and math.isfinite(vol_ratio)
            ):
                continue

            if prev_ma_short <= prev_ma_long:
                continue
            if today_close > prev_close * limit_down_ratio:
                continue
            if today_vol <= today_vol_ma * vol_mult:
                continue

            picks.append(
                Pick(
                    code=code,
                    score=vol_ratio,
                    reason=(
                        f"prev ma{short_ma} {prev_ma_short:.4f} > ma{long_ma} {prev_ma_long:.4f}, "
                        f"drop {(drop_ratio - 1) * 100:.2f}%, "
                        f"vol {vol_ratio:.2f}x > {vol_mult:.2f}x"
                    ),
                    meta={
                        "prev_ma_short": prev_ma_short,
                        "prev_ma_long": prev_ma_long,
                        "prev_close": prev_close,
                        "close": today_close,
                        "drop_ratio": drop_ratio,
                        "volume": today_vol,
                        "vol_ma": today_vol_ma,
                        "vol_ratio": vol_ratio,
                    },
                )
            )
        return picks


register(UptrendLimitDownScreener())
