"""MA + volume expansion screener matching Go ``wtgo/pkg/screener/ma_volume.go``."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .core import BarContext, Pick, fetch_bars, float_param, int_param, register


class MaVolumeScreener:
    """Close above SMA with bullish candle and volume expansion."""

    name = "ma_volume"
    description = "收盘站上均线 + 阳线 + 放量突破前期均量"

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
        ma_window = int_param(params, "ma_window", 20, 2)
        vol_window = int_param(params, "vol_window", 5, 1)
        vol_mult = float_param(params, "vol_mult", 1.5, 0.0)
        req = max(ma_window, vol_window + 1)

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
            sma = sum(float(b["close"]) for b in bars[-ma_window:]) / ma_window
            avg_vol = sum(float(b["volume"]) for b in bars[-1 - vol_window : -1]) / vol_window
            if avg_vol <= 0:
                continue
            if last["close"] <= sma:
                continue
            if last["close"] <= last["open"]:
                continue
            if last["volume"] < vol_mult * avg_vol:
                continue

            vol_ratio = float(last["volume"]) / avg_vol
            picks.append(
                Pick(
                    code=code,
                    score=vol_ratio,
                    reason=f"ma_volume close={last['close']:.2f}>sma{ma_window}={sma:.2f} vol_ratio={vol_ratio:.2f}",
                    meta={
                        "ma_window": ma_window,
                        "vol_window": vol_window,
                        "vol_mult": vol_mult,
                        "close": float(last["close"]),
                        "open": float(last["open"]),
                        "sma": sma,
                        "volume": float(last["volume"]),
                        "avg_vol": avg_vol,
                        "vol_ratio": vol_ratio,
                    },
                )
            )
        return picks


register(MaVolumeScreener())
