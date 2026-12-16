"""观察查询与展示契约，版本字段使用不透明修订标识。"""
from datetime import date
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

API_PREFIX = '/v1/market-observation'
UI_PREFIX = '/v1/ui/market-observation'
SCHEMA_VERSION = 'market-observation/1'
USAGE = dict(permitted_use='internal_research', authoritative_market_data=False,
             causal_eligible=False, executable=False, redistribution_allowed=False)

class ObservationField(BaseModel):
    model_config=ConfigDict(extra='allow')
    label:str=Field(min_length=1)
    data_type:Literal['number','integer','string','date','datetime']
    nullable:bool=True
    required:bool=False
    unit:str|None=None

class SeriesQuery(BaseModel):
    """时序与导出共享的查询口径和固定版本。"""
    model_config = ConfigDict(extra='forbid')
    metric_id: str = Field(min_length=1, max_length=100, pattern=r'^[a-zA-Z0-9_.-]+$')  # 目录中登记的指标 ID。
    snapshot_id: str | None = None  # 客户端固定的目录修订。
    dataset_version: str | None = None  # 预期的数据集版本。
    start: date | None = None  # 起始观察日，含当天；缺省读取最早可用日期。
    end: date | None = None  # 截止观察日，含当天；缺省读取最新可用日期。
    fields: str | None = Field(default=None, max_length=2000)  # 逗号分隔的输出字段，缺省使用全部字段。
    cursor: str | None = None  # 由上次同条件查询返回的分页位置。
    limit: int = Field(default=500, ge=1, le=1000)  # 每页行数。
    window: int | None = Field(default=None, ge=2, le=2000)  # 通道计算的观察值个数，缺省采用指标配置。
    k: float | None = Field(default=None, ge=0, le=10)  # 通道标准差倍数，缺省采用指标配置。
    method: Literal['sma', 'ema', 'ema_moments'] | None = None  # 通道算法，缺省采用指标配置。
    pcr_type: Literal['oi', 'volume'] | None = None  # PCR 数量口径，缺省采用指标配置。
    segments: str = Field(default='main', max_length=24)  # 破净板块非空多选，逗号分隔；默认沪深主板。
    as_of: date | None = None  # 请求历史当时可得口径，尚无可验证时点时返回 422。

    @model_validator(mode='after')
    def check_dates(self):
        from .breaknet import selected_segments
        self.segments = ','.join(selected_segments(self.segments))
        if self.start and self.end and self.start > self.end:
            raise ValueError('起始日期须早于或等于截止日期')
        return self

class ObservationError(Exception):
    def __init__(self, code: str, detail: str, status: int = 400):
        self.code, self.detail, self.status = code, detail, status
        super().__init__(detail)

class ExportQuery(SeriesQuery):
    format: Literal['csv','json','jsonl'] = 'jsonl'

class UIExportQuery(ExportQuery):
    format: Literal['csv','json','jsonl'] = 'csv'

class SeriesPage(BaseModel):
    metric_id: str
    snapshot_id: str
    dataset_version: str
    definition: dict[str, Any]
    rows: list[dict[str, Any]]
    next_cursor: str | None
    total: int
    coverage: dict[str, Any]
    usage: dict[str, Any] = Field(default_factory=lambda: dict(USAGE))
