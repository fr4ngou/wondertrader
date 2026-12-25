"""Turtle breakout screener matching Go ``wtgo/pkg/screener/turtle_trade.go``."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, int_param, register


class TurtleTradeScreener:
    """Breakout above prior N-bar high with turnover filter and bullish candle."""

    name = "turtle_trade"
    description = "突破前 N 根最高价 + 成交额达标 + 实体真阳线"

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
        window = int_param(params, "window", 20, 2)
        min_turnover = float_param(params, "min_turnover", 1e8, 0.0)
        req = window + 1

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
            prev = bars[-2]
            high_n = max(float(b["high"]) for b in bars[-1 - window : -1])

            if last["close"] <= high_n:
                continue
            if min_turnover > 0 and last["money"] < min_turnover:
                continue
            if last["close"] <= last["open"]:
                continue
            if last["close"] <= prev["close"]:
                continue

            score = float(last["money"]) if last["money"] > 0 else float(last["volume"])
            picks.append(
                Pick(
                    code=code,
                    score=score,
                    reason=f"turtle_trade breakout {window}d close={last['close']:.2f}>{high_n:.2f}",
                    meta={
                        "window": window,
                        "close": float(last["close"]),
                        "open": float(last["open"]),
                        "prev_close": float(prev["close"]),
                        "high_n": high_n,
                        "money": float(last["money"]),
                        "volume": float(last["volume"]),
                    },
                )
            )
        return picks


register(TurtleTradeScreener())
