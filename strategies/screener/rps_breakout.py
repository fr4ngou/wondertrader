"""RPS relative-strength breakout screener matching Go ``wtgo/pkg/screener/rps_breakout.go``."""
from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, int_param, register


def _average_percentile_ranks(values: Sequence[float]) -> list[float]:
    """Compute average-tie percentile ranks matching ``pandas.Series.rank(pct=True) * 100``."""
    n = len(values)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda idx: values[idx])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        val = values[order[i]]
        while j + 1 < n and values[order[j + 1]] == val:
            j += 1
        avg_rank = ((i + 1) + (j + 1)) / 2.0
        pct = avg_rank / n * 100.0
        for k in range(i, j + 1):
            ranks[order[k]] = pct
        i = j + 1
    return ranks


class RPSBreakoutScreener:
    """Cross-sectional relative price strength percentile rank with near-high filter."""

    name = "rps_breakout"
    description = "过去 period 根涨幅横截面百分位 RPS 达标 + 接近阶段高点"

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
        lookback = int_param(params, "period", 120, 2)
        threshold = min(100.0, float_param(params, "threshold", 90.0, 0.0))
        near_high_ratio = min(1.0, float_param(params, "near_high_ratio", 0.90, 0.0))
        req = lookback + 1

        candidates: list[tuple[str, float, float, float, float]] = []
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
            base = float(bars[-1 - lookback]["close"])
            if base <= 0:
                continue
            pct = (float(last["close"]) - base) / base
            if not math.isfinite(pct):
                continue
            max_high = max(float(b["high"]) for b in bars[-lookback:])
            candidates.append((code, pct, float(last["close"]), max_high, base))

        if not candidates:
            return []

        rps_scores = _average_percentile_ranks([c[1] for c in candidates])
        picks: list[Pick] = []
        for (code, pct, last_close, max_high, base), rps in zip(candidates, rps_scores):
            if rps >= threshold and last_close >= max_high * near_high_ratio:
                picks.append(
                    Pick(
                        code=code,
                        score=rps,
                        reason=f"rps({lookback})={rps:.2f} pct={pct * 100:.2f}% close={last_close:.2f}/{max_high:.2f}",
                        meta={
                            "period": lookback,
                            "rps": rps,
                            "return": pct,
                            "close": last_close,
                            "base_close": base,
                            "max_high": max_high,
                            "near_high_ratio": near_high_ratio,
                        },
                    )
                )
        return picks


register(RPSBreakoutScreener())
