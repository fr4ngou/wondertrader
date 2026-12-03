"""从明文配置读取观察数据位置和任务运行参数。"""

import json
from datetime import date
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class TaskConfig:
    """覆盖单个任务的运行设置，缺省时间沿用任务声明。"""

    enabled: bool = True  # 是否参与手动批次和常驻调度。
    interval_sec: float | None = None  # 两次调度之间的秒数。
    timeout_sec: float | None = None  # 每次采集执行的超时秒数。

    def __post_init__(self):
        """拒绝无法调度的任务时间。"""
        if type(self.enabled) is not bool:
            raise ValueError('enabled 须为布尔值')
        for seconds in (self.interval_sec, self.timeout_sec):
            if seconds is not None and not 0 < seconds < float('inf'):
                raise ValueError('任务时间须为有限的正秒数')


@dataclass(frozen=True)
class ObservationConfig:
    """观察数据和调度的本地配置。"""

    data_root: Path  # 观察 Parquet、目录元数据和状态数据库的根目录。
    max_workers: int = 6  # 同时运行采集函数的线程数。
    wt_daily_root: Path | None = None  # 可选的 WT 日线读取目录。
    request_timeout_sec: float = 20.0  # HTTP 每个连接和读取操作的超时秒数。
    tasks: dict[str, TaskConfig] = field(default_factory=dict)  # 按任务 ID 覆盖调度参数。

    start_date: str | None = None  # 指定本次采集的起始日，缺省按各表历史续接。
    overlap_days: int = 7  # 各来源重查近期自然日的长度，用于迟到记录和订正。
    end_date: str | None = None  # 指定本次采集的截止日，缺省按上海时间最近收盘日。

    def __post_init__(self):
        """在创建线程池和 HTTP 客户端之前校验运行参数。"""
        for day in (self.start_date, self.end_date):
            if day is not None and date.fromisoformat(day).isoformat() != day:
                raise ValueError('采集日期须为 YYYY-MM-DD')
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError('采集起始日须早于或等于截止日')
        if type(self.overlap_days) is not int or self.overlap_days < 1:
            raise ValueError('重查天数须为正整数')
        if type(self.max_workers) is not int or self.max_workers < 1:
            raise ValueError('max_workers 须为正整数')
        if not 0 < self.request_timeout_sec < float('inf'):
            raise ValueError('request_timeout_sec 须为有限的正秒数')


def load_config(path: Path, *, content: bytes | None = None) -> ObservationConfig:
    """读取 JSON 或复用已核对的原始字节，相对路径沿配置文件所在目录解释。"""
    path = Path(path).resolve()
    values = json.loads(path.read_bytes() if content is None else content)
    if not values['data_root']:
        raise ValueError('data_root 须指定观察目录')
    values['data_root'] = path.parent / values['data_root']
    if values.get('wt_daily_root') is not None:
        values['wt_daily_root'] = path.parent / values['wt_daily_root']
    values['tasks'] = {key: TaskConfig(**item) for key, item in values.get('tasks', {}).items()}
    return ObservationConfig(**values)
