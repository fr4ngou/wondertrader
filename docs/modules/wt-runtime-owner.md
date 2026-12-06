# 独立运行体宿主与分析窗口

源码目录：`apps/wt_runtime/`、`apps/analysis_window_producer/`。负责 WonderTrader 受管执行生命周期控制、恢复对账、`AccountAllocation` 共享账户多策略分账与分析窗口原子发布。

## 关键组件

- **执行配置与调度（`execution_configured.py`）**：组装策略上下文、共享账户分账、后台资金约束刷新与双锁 `_ProjectionPublisher`（前台预览写入不阻塞后台刷新 I/O）；按资源隔离执行停机清理并保留首错收据。
- **恢复与控制代（`execution_recovery.py`）**：校验前代控制目录、原生状态摘要与源码绑定，安全限流读取上代策略投影（上限 4 MiB），支持 `record_clean`、`resume_clean` 与 `resume_reconciled`。
- **分析窗口消费（`execution_market_window.py`、`apps/analysis_window_producer/`）**：校验窗口发布时间戳与策略核心决策截止；区分正常发布窗口滚动（返回等待本轮）与真实未来数据越界（硬拒绝）。
- **分账账本（`account_allocation.py`）**：见 [同账户策略份额归属规格](../specs/account-strategy-allocation.md)。

## wtpy 受管策略

Windows 运行包由同一个 WT 服务控制器管理单个 wtpy 策略实例。运行配置登记明确的策略入口，当前发行包内置八 ETF。固定控制目录保存运行代和状态，策略原有状态目录继续保存策略账本和原委托映射。受管组件在同一 Windows Job 中持有 Python 策略进程，以本代就绪、停止和关闭回执驱动生命周期。进程就绪与 QMT 通道就绪分别发布，断线期间继续等待原连接恢复。

停止时先关闭策略派发入口，并关闭策略的只读连接，唤醒等待账户或历史响应的回调。随后依次停止行情、HFT 时钟和交易回报，最后关闭策略账本。只有子进程发布关闭回执且原 Job 已退出才确认正常停止。异常退出保留原账本，显式启动时由原策略核对持仓、委托和成交。受管服务复用原 CURRENT 和状态投影，交易接入继续由 QMT Proxy 提供。旧 CTA 组件保持原配置类型。

## 历史源码闭包维护约束

`apps/wt_runtime/source_closures/` 仅允许保留**最多 5 个正式历史版本**（当前保留最新版本 `0.1.0a18+workingorders.2`），超出数量时清理最旧版本，完整源码构造历史通过 Git 提交记录追溯。见 [wt_runtime README](../../apps/wt_runtime/README.md)。
