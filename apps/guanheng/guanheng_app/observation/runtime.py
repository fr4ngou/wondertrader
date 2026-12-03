"""观衡读取入口，旧采集器在过渡期显式使用原存储。"""

from .contracts import ObservationError
from .simple_store import SimpleObservationReader, SimpleStore


def build_reader(root):
    """从显式配置的观察根目录创建当前读侧。"""
    if not root:
        raise ObservationError('not_configured', '尚未配置独立市场观察数据', 503)
    return SimpleObservationReader(SimpleStore(root))


def build_prepared_reader(root):
    """预加载 Parquet 依赖，读侧加载失败时保留应用其他工作区。"""
    try:
        if root:
            import pyarrow.parquet
        return build_reader(root)
    except ObservationError:
        raise
    except Exception as error:
        raise ObservationError('observation_runtime_unavailable',
            '市场观察读取依赖加载失败，请检查本次安装的运行库', 503) from error


def build_legacy_reader(root):
    """供尚未迁移的采集、验证和离线归档命令使用。"""
    from .query import ObservationReader
    from .storage import ContentStore, SnapshotRepository

    if not root:
        raise ObservationError('not_configured', '尚未配置独立市场观察数据', 503)
    return ObservationReader(SnapshotRepository(root), ContentStore(root))


def market_client_factory():
    """读取显式连接配置；只在来源请求时创建原SDK，不保存凭据到快照。"""
    from ..settings import ConsoleSettings
    settings=ConsoleSettings.from_environment()
    def create(seconds):
        from guanheng_market_client import MarketClient
        if not settings.wondertrader_market_url or not settings.wondertrader_market_token.get_secret_value():
            raise ObservationError('market_source_not_configured','尚未配置统一行情连接',503)
        kwargs=dict(timeout=min(seconds,settings.wondertrader_market_timeout_seconds))
        if settings.wondertrader_market_connect_ip:kwargs['connect_ip']=settings.wondertrader_market_connect_ip
        return MarketClient(settings.wondertrader_market_url,settings.wondertrader_market_token.get_secret_value(),**kwargs)
    return create
