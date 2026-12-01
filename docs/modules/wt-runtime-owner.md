# 独立运行体宿主与分析窗口

源码目录：`apps/wt_runtime/`、`apps/analysis_window_producer/`。负责 WonderTrader 受管执行生命周期控制、恢复对账、`AccountAllocation` 共享账户多策略分账与分析窗口原子发布。

## 关键组件

- **执行配置与调度（`execution_configured.py`）**：组装策略上下文、共享账户分账、后台资金约束刷新与双锁 `_ProjectionPublisher`（前台预览写入不阻塞后台刷新 I/O）；按资源隔离执行停机清理并保留首错收据。
- **恢复与控制代（`execution_recovery.py`）**：校验前代控制目录、原生状态摘要与源码绑定，安全限流读取上代策略投影（上限 4 MiB），支持 `record_clean`、`resume_clean` 与 `resume_reconciled`。
- **分析窗口消费（`execution_market_window.py`、`apps/analysis_window_producer/`）**：校验窗口发布时间戳与策略核心决策截止；区分正常发布窗口滚动（返回等待本轮）与真实未来数据越界（硬拒绝）。
- **分账账本（`account_allocation.py`）**：见 [同账户策略份额归属规格](../specs/account-strategy-allocation.md)。

## 历史源码闭包维护约束

`apps/wt_runtime/source_closures/` 仅允许保留**最多 5 个正式历史版本**（当前保留最新版本 `0.1.0a18+workingorders.2`），超出数量时清理最旧版本，完整源码构造历史通过 Git 提交记录追溯。见 [wt_runtime README](../../apps/wt_runtime/README.md)。
