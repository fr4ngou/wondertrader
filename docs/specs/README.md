# 核心功能规格索引

规格只描述当前生效的系统契约、持久化边界、容错等级与验收口径；历史过程不在此保留。

| 规格 | 覆盖范围 |
|---|---|
| [存储路径配置](storage-path-configuration.md) | 统一环境路径配置、正式数据与可重建工作区隔离、存储恢复顺序 |
| [WonderTrader 私有状态持久化](wt-private-persistence.md) | 私有路径、SQLite WAL 提交边界、按变化保存与去重规则 |
| [同账户策略份额归属](account-strategy-allocation.md) | 共享模拟账户多策略分账、资金/可卖校验、派发绑定、费用及成本归属 |
| [执行故障核查与恢复](execution-fault-recovery.md) | 故障分级、重启对账准入、未知委托核查、分析窗口与状态模型身份 |
| [原生策略受管退出](native-cta-shutdown.md) | 信号安全停止、生产者排空顺序与依赖释放生命周期 |
| [原生制品发布与上游维护](native-release-and-upstream.md) | 制品身份、编译运行分离、上游基线与差异控制 |
| [策略目录与版本选择](strategy-catalog.md) | 只读策略目录、版本筛选与观衡页面边界 |
| [本地持续集成](local-continuous-integration.md) | 源码指纹绑定、文档/软件/执行链三阶段检查与本地集成流程 |
| [QMT Proxy 与客户端 SDK](qmt-cpp-adapters.md) | 独立客户端、WT 适配器与 QMT 接入代理的行情、历史和交易接口 |
| [规格模板](TEMPLATE.md) | 新增或修订核心规格的标准结构 |
