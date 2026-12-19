"""读取策略清单（同源复用 strategies.host.manifest），生成页面描述及本次启动的有效参数。"""
from pathlib import Path
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from strategies.host.manifest import (  # noqa: E402
    StrategyManifest,
    discover_strategies,
    field_type,
    matches_type as matches,
)


class RunOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    instruments: list[str] | None = None
    benchmarks: list[str] | None = None
    parameters: dict[str, bool | int | float | str | None] = Field(default_factory=dict)


class CtaSlippage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: int = Field(default=0, ge=0, le=2147483647, strict=True)
    unit: Literal['ticks', 'bps'] = 'ticks'


class Manifest(StrategyManifest):
    """兼容观衡 Web 调用签名的统一策略清单（同时支持 schema_version 1 与 2）。"""

    def settings(self, overrides=None) -> dict:
        return self.resolve_settings(overrides)


__all__ = [
    'CtaSlippage',
    'Manifest',
    'RunOptions',
    'discover_strategies',
    'field_type',
    'matches',
]
