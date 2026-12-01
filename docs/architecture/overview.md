# 系统架构总览

观衡量化交易系统由 **WonderTrader 原生行情/执行层**、**Python 运行时控制层** 与 **观衡只读工作台** 三层组成。交易执行与展示完全隔离：关闭观衡不影响行情接收、策略调度与风控执行。

```mermaid
flowchart LR
    MarketSrc[QMT/公开数据源] --> DataMod[行情与日线模块]
    DataMod --> Storage[(正式行情 DSB/DMB)]
    DataMod --> Runtime[独立运行体宿主]
    Runtime --> Strategy[策略与份额规划]
    Strategy --> Exec[标准交易插件 / 宿主]
    Exec --> Broker[QMT / 模拟与实盘券商]
    Runtime -. 只读快照 .-> Observer[观衡工作台与后端]
    Storage -. 只读查询 .-> Observer
```

## 分层职责与事实所有者

1. **数据源与存储层（[行情与日线模块](../modules/market-data.md)）**：采集并校验实时 tick、分钟缺口与全市场日线，写入永久保护的正式行情存储目录。
2. **执行与运行时层（[独立运行体](../modules/wt-runtime-owner.md)、[交易执行](../modules/execution.md)、[策略运行](../modules/strategy-runtime.md)）**：拥有策略计算、共享账户多策略分账、委托身份绑定与未知订单查单对账，遵循四级故障边界（[执行故障恢复规格](../specs/execution-fault-recovery.md)）。
3. **只读观察层（[观衡平台](../modules/observer-platform.md)）**：提供总览、行情、市场观察、策略详情与回测查看，不持有交易私钥或下单写权限。

详细并发模型与架构决策清单见 [WonderTrader 原生框架](wondertrader-framework.md) 与 [架构索引](README.md)。
