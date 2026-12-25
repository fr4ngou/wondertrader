"""Limit-up shakeout screener matching Go ``wtgo/pkg/screener/limit_up_shakeout.go``."""
from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, register


class LimitUpShakeoutScreener:
    """Yesterday limit-up followed by high-volume bearish bar holding yesterday's close."""

    name = "limit_up_shakeout"
    description = "涨停洗盘：昨日涨停 + 今日放量收阴 + 最低价不破昨收"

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
        limit_up_ratio = float_param(params, "limit_up_ratio", 1.095, 1.0)
        vol_mult = float_param(params, "vol_mult", 2.0, 0.0)
        req = 3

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
            prev2 = bars[-3]
            prev1 = bars[-2]
            today = bars[-1]

            prev2_close = float(prev2["close"])
            prev1_close = float(prev1["close"])
            prev1_vol = float(prev1["volume"])
            if prev2_close <= 0 or prev1_close <= 0 or prev1_vol <= 0:
                continue

            today_open = float(today["open"])
            today_close = float(today["close"])
            today_low = float(today["low"])
            today_vol = float(today["volume"])

            prev1_gain_ratio = prev1_close / prev2_close
            vol_ratio = today_vol / prev1_vol
            if not (math.isfinite(prev1_gain_ratio) and math.isfinite(vol_ratio)):
                continue

            if prev1_close < prev2_close * limit_up_ratio:
                continue
            if today_close >= today_open:
                continue
            if today_vol <= prev1_vol * vol_mult:
                continue
            if today_low < prev1_close:
                continue

            picks.append(
                Pick(
                    code=code,
                    score=vol_ratio,
                    reason=(
                        f"prev gain {(prev1_gain_ratio - 1) * 100:.2f}%, "
                        f"vol {vol_ratio:.2f}x > {vol_mult:.2f}x, "
                        f"low {today_low:.4f} >= prev close {prev1_close:.4f}"
                    ),
                    meta={
                        "prev2_close": prev2_close,
                        "prev1_close": prev1_close,
                        "prev1_gain_ratio": prev1_gain_ratio,
                        "open": today_open,
                        "close": today_close,
                        "low": today_low,
                        "volume": today_vol,
                        "prev1_volume": prev1_vol,
                        "vol_ratio": vol_ratio,
                    },
                )
            )
        return picks


register(LimitUpShakeoutScreener())
