"""读取策略清单（同源复用 strategies.host.manifest），生成页面描述及本次启动的有效参数。"""
from pathlib import Path
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from strategies.backtest_paths import JOINT_CTA_STRATEGY, PORTFOLIO_FILE
from strategies.host.manifest import (  # noqa: E402
    StrategyManifest,
    discover_strategies,
    field_type,
    matches_type as matches,
)


STRATEGY_ID = r'^[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,63}$'
GROUP_PATTERN = r'^[A-Za-z0-9_.+@-]{1,64}$'
DRAFTS_FILENAME = 'strategy-drafts.json'


class RunOptions(BaseModel):
    """清单解析前的输入，主策略和成员共用。"""
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    instruments: list[str] | None = None  # 交易标的
    benchmarks: list[str] | None = None  # 对照标的
    parameters: dict[str, bool | int | float | str | None] = Field(default_factory=dict)  # 清单字段


class StrategyDraft(RunOptions):
    """只保存策略输入；运行条件由目标入口重新确认。"""
    strategy: str = Field(pattern=STRATEGY_ID)  # 本地清单编号
    version: str = Field(min_length=1, max_length=64)  # 来源可执行版本
    group_id: str | None = Field(default=None, pattern=GROUP_PATTERN)  # 空值代表单策略
    group_revision: str | None = Field(default=None, min_length=1, max_length=64)  # 成员定义版本
    overrides: dict[str, RunOptions] = Field(default_factory=dict, max_length=15)  # 成员编号到输入

    @model_validator(mode='after')
    def check_group(self):
        if bool(self.group_id) != bool(self.group_revision) or (self.overrides and not self.group_id):
            raise ValueError('组编号和修订须同时提供，成员参数须归属组合')
        return self


class CtaSlippage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: int = Field(default=0, ge=0, le=2147483647, strict=True)
    unit: Literal['ticks', 'bps'] = 'ticks'


class Manifest(StrategyManifest):
    """兼容观衡 Web 调用签名的统一策略清单（同时支持 schema_version 1 与 2）。"""

    def settings(self, overrides=None) -> dict:
        return self.resolve_settings(overrides)


__all__ = [
    'JOINT_CTA_STRATEGY',
    'PORTFOLIO_FILE',
    'CtaSlippage',
    'Manifest',
    'RunOptions',
    'discover_strategies',
    'field_type',
    'matches',
]
