"""独立观察仓的读取入口。"""

from .contracts import ObservationError
from .simple_store import SimpleObservationReader, SimpleStore


def build_reader(root):
    """从显式配置的观察根目录创建当前读侧。"""
    if not root:
        raise ObservationError('not_configured', '尚未配置独立市场观察数据', 503)
    return SimpleObservationReader(SimpleStore(root, read_only=True))


def build_prepared_reader(root):
    """预加载 Parquet 依赖，读侧加载失败时保留应用其他工作区。"""
    try:
        if root:
            import pyarrow.parquet as _parquet  # noqa: F401
        return build_reader(root)
    except ObservationError:
        raise
    except Exception as error:
        raise ObservationError('observation_runtime_unavailable',
            '市场观察读取依赖加载失败，请检查本次安装的运行库', 503) from error
