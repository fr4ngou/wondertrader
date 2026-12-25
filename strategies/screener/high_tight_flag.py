"""High tight flag screener matching Go ``wtgo/pkg/screener/high_tight_flag.go``."""
from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, int_param, register


class HighTightFlagScreener:
    """Strong momentum followed by tight high-level consolidation and volume contraction."""

    name = "high_tight_flag"
    description = "高旗形整理：强动量 + 极度收敛 + 高位抗跌 + 缩量"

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
        momentum_window = int_param(params, "momentum_window", 40, 2)
        consolidation_window = int_param(params, "consolidation_window", 10, 2)
        vol_window = int_param(params, "vol_window", 20, 1)
        min_momentum_ratio = float_param(params, "min_momentum_ratio", 1.6, 0.0)
        max_consolidation_ratio = float_param(params, "max_consolidation_ratio", 1.15, 0.0)
        min_high_level_ratio = float_param(params, "min_high_level_ratio", 0.8, 0.0)
        max_vol_ratio = float_param(params, "max_vol_ratio", 0.6, 0.0)
        req = max(momentum_window, consolidation_window, vol_window + 1)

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
            last = bars[-1]
            tail_m = bars[-momentum_window:]
            tail_c = bars[-consolidation_window:]

            high_m = max(float(b["high"]) for b in tail_m)
            low_m = min(float(b["low"]) for b in tail_m)
            high_c = max(float(b["high"]) for b in tail_c)
            low_c = min(float(b["low"]) for b in tail_c)
            vol_ma = sum(float(b["volume"]) for b in bars[-1 - vol_window : -1]) / vol_window

            if low_m <= 0 or low_c <= 0 or high_m <= 0 or vol_ma <= 0:
                continue

            momentum_ratio = high_m / low_m
            consolidation_ratio = high_c / low_c
            high_level_ratio = low_c / high_m
            vol_ratio = float(last["volume"]) / vol_ma

            if not (
                math.isfinite(momentum_ratio)
                and math.isfinite(consolidation_ratio)
                and math.isfinite(high_level_ratio)
                and math.isfinite(vol_ratio)
            ):
                continue

            if momentum_ratio <= min_momentum_ratio:
                continue
            if consolidation_ratio >= max_consolidation_ratio:
                continue
            if low_c < high_m * min_high_level_ratio:
                continue
            if float(last["volume"]) >= vol_ma * max_vol_ratio:
                continue

            picks.append(
                Pick(
                    code=code,
                    score=momentum_ratio,
                    reason=(
                        f"momentum {momentum_ratio:.2f}x > {min_momentum_ratio:.2f}x, "
                        f"consolidation {consolidation_ratio:.2f}x < {max_consolidation_ratio:.2f}x, "
                        f"vol {vol_ratio:.2f}x < {max_vol_ratio:.2f}x"
                    ),
                    meta={
                        "momentum_ratio": momentum_ratio,
                        "consolidation_ratio": consolidation_ratio,
                        "high_level_ratio": high_level_ratio,
                        "vol_ratio": vol_ratio,
                        "high_m": high_m,
                        "low_m": low_m,
                        "high_c": high_c,
                        "low_c": low_c,
                        "vol_ma": vol_ma,
                        "volume": float(last["volume"]),
                        "close": float(last["close"]),
                    },
                )
            )
        return picks


register(HighTightFlagScreener())
