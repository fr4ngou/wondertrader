# 当前运行事实快照

状态：四级容错治理、代码去冗余与文档清理已验证通过并集成至本地 `master`。

## 运行基线（`master`）

- **行情与日线**：独立日线维护与分钟连续补齐已接通；`packages/unified-daily-data/` 与 `apps/analysis_window_producer/` 承担行情聚合与分析窗口发布。`QmtHostEndpoint.cpp` 支持提交前远端超时下轮重连，`QmtPollingParser` 单条异常快照跳过并保留日志记录。
- **执行与多策略分账**：`AccountAllocation` 接入当前逐笔费用与差额更正，结合 `PRAGMA schema_version` 与触发器/派生计数联动校验消除热路径重复全库扫描；`execution_configured.py` 完成两段锁非阻塞投影发布、每策略独立刷新异常隔离、超时中断与停机资源隔离；`StandardQmtTrader.cpp::orderAction` 前置零分配拦截非法撤单参数。
- **观衡只读平台**：`127.0.0.1:18143` 提供总览、行情、市场观察（破净、沪深与全 A 估值、市值/GDP 比值）、策略及回测查看；策略页直接读取已发布目标事实。
- **可移植性与源码闭包治理**：构建与路径配置统一经 `WT_BUILD_ROOT` / `GUANHENG_STORAGE_CONFIG` 注入；`apps/wt_runtime/source_closures/` 收敛至 `0.1.0a18+workingorders.2`，上限规范见 [文档与闭包规范](../development/documentation.md#运行时历史源码闭包保留规则)；变更明细见 [变更记录](../CHANGELOG.md)。
