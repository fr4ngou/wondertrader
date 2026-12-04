# 系统架构与决策索引

- [系统架构总览](overview.md)：系统分层、事实归属、容错隔离与模块边界。
- [WonderTrader 原生框架与并发模型](wondertrader-framework.md)：上游 C++ 宿主、引擎、线程模型与上下文契约。

## 保留的关键架构决策（ADR）

| 决策记录 | 主题 |
|---|---|
| [ADR-0004](adr/0004-core-trading-product-scope.md) | 确定核心交易与只读观察边界，退出无关平台组件 |
| [ADR-0016](adr/0016-independent-wt-runtime-and-observer.md) | 独立运行体执行与观衡只读观察进程解耦 |
| [ADR-0025](adr/0025-unified-daily-data-owner.md) | 全市场日线统一所有者与权威发布 |
| [ADR-0030](adr/0030-wt-private-persistence.md) | WonderTrader 私有持久化路径与按变化保存 |
| [ADR-0033](adr/0033-current-broker-fees.md) | 券商当前逐笔费用接入与差额更正合同 |
| [ADR-0034](adr/0034-strategy-start-and-account-readiness.md) | 策略启动恢复与账户交易就绪资格分离 |
| [ADR-0035](adr/0035-shared-account-net-allocation.md) | 共享账户多策略净额计划与内部划转 |
| [ADR-0036](adr/0036-storage-path-configuration.md) | 统一受控存储路径配置注入 |
| [ADR-0037（提案）](adr/0037-qmt-proxy-sdk.md) | QMT Proxy 的独立客户端 SDK 与部署职责 |
| [ADR 模板](adr/TEMPLATE.md) | 新增长期架构决策的记录格式 |
