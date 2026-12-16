"""观衡的启动配置。部署文件中的字段优先于环境变量。"""

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator


class SettingsFileError(ValueError):
    """可以在启动终端直接显示的配置文件错误。"""


def default_strategy_root():
    """源码运行使用工程的策略目录，独立部署可以显式指定。"""
    return str(Path(__file__).resolve().parents[3] / "strategies")


def default_backtest_root():
    """源码运行默认使用工程 build；安装到独立环境时沿用部署配置。"""
    repo = Path(__file__).resolve().parents[3]
    if (repo / "strategies/backtest_paths.py").is_file():
        return str(repo / "build/backtests")
    return ""


class StrategyRegistration(BaseModel):
    """由部署明确登记的策略身份，只供观衡目录展示。"""

    model_config = ConfigDict(extra='forbid', frozen=True)
    strategy_id: str = Field(pattern=r'^[A-Za-z0-9_.+-]{1,64}$')  # WT部署声明的策略ID。
    strategy_version: str = Field(pattern=r'^[A-Za-z0-9_.+-]{1,64}$')  # 同一策略声明的非空版本。
    display_name: str = Field(min_length=1, max_length=80, pattern=r'^[^\x00-\x1f\x7f]+$')  # 用户可见的策略名。


class ConsoleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    wondertrader_market_url: str = ""
    wondertrader_market_token: SecretStr = SecretStr("")
    wondertrader_market_connect_ip: str = ""
    # 旧部署的本机配对目录。异机使用独立协议桩和脱敏能力配置。
    qmt_market_pair_dir: str = ""
    # 由公开 proto 生成的客户端模块目录。
    qmt_client_stubs: str = ""
    # 只包含 operations 和 calendar_coverage 的行情配置路径。
    qmt_market_capabilities_file: str = ""
    # 行情客户端的 mTLS 连接配置。
    qmt_market_client_config: str = ""
    # 策略持仓表使用的独立 WT 只读最近报价连接。
    position_quote_url: str = ""
    position_quote_token: SecretStr = SecretStr("")
    # 来源历史首次读取会解码整只证券；部署预算沿SDK最大30秒，默认2秒保持。
    wondertrader_market_timeout_seconds: float = Field(default=2.0, gt=0, le=30.0)
    # 显式选择来源标签读取；默认标准化服务的单位和时间合同保持。
    wondertrader_history_semantics: Literal["canonical", "source"] = "canonical"
    # 当前实例公开指针绝对路径；非空时每轮读取，优先于固定四项身份，缺失时等待恢复。
    wt_current_file: str = ""
    # 原版 WtMonSvr 在本机的连接配置文件，包含服务端专用凭据。
    native_wt_monitor_config: str = ""
    # 只读实例清单绝对路径；空值保持单实例运维输出。显式构造和部署共用原环境入口。
    wt_instance_catalog: str = Field(default_factory=lambda: os.environ.get("GUANHENG_WT_INSTANCE_CATALOG", ""))
    # 只读策略登记。默认空列表；配置在Web启动时读取，运行事实另由WT发布。
    strategy_registrations: tuple[StrategyRegistration, ...] = Field(default=(), max_length=32)
    # WT公开状态绝对路径；当前指针为空时使用固定四项，不加载运行配置或凭据。
    wt_status_file: str = ""
    # 固定模式控制UUID，属于本次启动代。
    wt_control_id: str = ""
    # 固定模式逻辑实例UUID，与控制UUID分别校验。
    wt_instance_id: str = ""
    # 固定模式转接的 WT 发布摘要，允许缺省。
    wt_configuration_sha256: str = ""
    # 账户页的只读来源，默认沿 WT 策略发布。
    account_source: Literal['wt_strategy','wt_account_publication','qmt_proxy'] = 'wt_strategy'
    archive_receipts_dir: str = ''
    market_data_config: str = ''  # 管理器为本地或混合回测发布的存储和交易日历配置。
    collection_enabled: bool = False
    runs_root: str = ''
    # 兼容旧配置。账户直查只需要行情连接和公开协议桩。
    qmt_account_pair_dir: str = ''
    # 显式配置的旧版外部账户快照。
    qmt_account_snapshot_file: str = ''
    # CTA、HFT 和八 ETF 启动清单及脚本所在的策略根目录，Web 启动时读取。
    strategy_root: str = Field(default_factory=default_strategy_root)
    # wtpy 单独安装时填写其解释器绝对路径，留空使用启动观衡的 Python。
    backtest_python: str = ""
    # 在线 WatchDog 策略解释器，未指定时使用观衡当前 Python。
    online_python: str = ""
    # 回测进程和报告读取共用的根目录。
    backtest_archive_root: str = Field(default_factory=default_backtest_root)
    # 个人观察偏好根，安装目录之外显式准备；空值关闭，不影响行情或交易配置。
    watchlist_root: str = ""
    # 策略观察历史库的独立本地目录；空值保留本轮观察，启动时生效。
    live_strategy_history_root: str = ""
    observation_root: str = ""
    # 证券目录是部署时发布的只读制品；名称、拼音和规范证券身份在同一制品中闭合。
    security_catalog_file: str = ""

    @field_validator("strategy_root")
    @classmethod
    def validate_strategy_root(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("strategy_root 须为绝对路径")
        return value

    @property
    def uses_qmt_market(self):
        """任一 QMT 配置表示选择该来源；遗漏字段在运行状态报告配置错误。"""
        return bool(self.qmt_market_pair_dir or self.qmt_market_client_config)

    @classmethod
    def load(cls, path=None):
        """默认读取启动目录的 guanheng.local.json，显式指定的文件必须存在。"""
        source = Path(path) if path is not None else Path("guanheng.local.json")
        try:
            overrides = json.loads(source.read_text(encoding="utf-8-sig"))
        except FileNotFoundError as exc:
            if path is None:
                return cls.from_environment()
            raise SettingsFileError(f"找不到观衡配置文件 {source}") from exc
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SettingsFileError(f"无法读取观衡配置文件 {source}，请检查文件权限和 JSON 格式") from exc
        if not isinstance(overrides, dict):
            raise SettingsFileError(f"观衡配置文件 {source} 须为 JSON 对象")
        try:
            return cls.from_environment(overrides)
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
            raise SettingsFileError(f"请检查观衡配置字段 {fields}（配置文件 {source}）") from exc

    @classmethod
    def from_environment(cls, overrides=None):
        """环境提供缺省值，启动文件显式配置优先。"""
        # 旧环境可能继承WT部署参数；观衡不消费这些值，读取功能继续独立工作。
        values = dict(
            wondertrader_market_url=os.environ.get("GUANHENG_MARKET_URL", ""),
            wondertrader_market_token=os.environ.get("GUANHENG_MARKET_TOKEN", ""),
            wondertrader_market_connect_ip=os.environ.get("GUANHENG_MARKET_CONNECT_IP", ""),
            qmt_market_pair_dir=os.environ.get("GUANHENG_QMT_MARKET_PAIR_DIR", ""),
            qmt_market_client_config=os.environ.get("GUANHENG_QMT_MARKET_CLIENT_CONFIG", ""),
            qmt_client_stubs=os.environ.get("GUANHENG_QMT_CLIENT_STUBS", ""),
            qmt_market_capabilities_file=os.environ.get("GUANHENG_QMT_MARKET_CAPABILITIES_FILE", ""),
            position_quote_url=os.environ.get("GUANHENG_POSITION_QUOTE_URL", ""),
            position_quote_token=os.environ.get("GUANHENG_POSITION_QUOTE_TOKEN", ""),
            wondertrader_market_timeout_seconds=os.environ.get("GUANHENG_MARKET_TIMEOUT_SECONDS", "2"),
            wondertrader_history_semantics=os.environ.get("GUANHENG_HISTORY_SEMANTICS", "canonical"),
            native_wt_monitor_config=os.environ.get("GUANHENG_NATIVE_WT_MONITOR_CONFIG", ""),
            wt_current_file=os.environ.get("GUANHENG_WT_CURRENT_FILE", ""),
            wt_status_file=os.environ.get("GUANHENG_WT_STATUS_FILE", ""),
            wt_control_id=os.environ.get("GUANHENG_WT_CONTROL_ID", ""),
            wt_instance_id=os.environ.get("GUANHENG_WT_INSTANCE_ID", ""),
            wt_configuration_sha256=os.environ.get("GUANHENG_WT_CONFIGURATION_SHA256", ""),
            runs_root=os.environ.get('GUANHENG_RUNS_ROOT', ''),
            archive_receipts_dir=os.environ.get('GUANHENG_ARCHIVE_RECEIPTS_DIR', ''),
            market_data_config=os.environ.get('GUANHENG_MARKET_DATA_CONFIG', ''),
            account_source=os.environ.get('GUANHENG_ACCOUNT_SOURCE','wt_strategy'),
            qmt_account_pair_dir=os.environ.get('GUANHENG_QMT_ACCOUNT_PAIR_DIR', ''),
            qmt_account_snapshot_file=os.environ.get('GUANHENG_QMT_ACCOUNT_SNAPSHOT_FILE', ''),
            backtest_python=os.environ.get("GUANHENG_WTPY_PYTHON", ""),
            backtest_archive_root=os.environ.get("GUANHENG_BACKTEST_ARCHIVE_ROOT", default_backtest_root()),
            watchlist_root=os.environ.get("GUANHENG_WATCHLIST_ROOT", ""),
            live_strategy_history_root=os.environ.get("GUANHENG_LIVE_STRATEGY_HISTORY_ROOT", ""),
            observation_root=os.environ.get("GUANHENG_OBSERVATION_ROOT", ""),
            security_catalog_file=os.environ.get("GUANHENG_SECURITY_CATALOG_FILE", ""),
        )
        if "strategy_registrations" not in (overrides or {}):
            values["strategy_registrations"] = json.loads(os.environ.get("GUANHENG_STRATEGY_REGISTRATIONS", "[]"))
        return cls(**(values | (overrides or {})))
