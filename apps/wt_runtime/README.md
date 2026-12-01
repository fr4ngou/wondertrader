# WonderTrader 独立运行体包（`guanheng-wt-runtime`）

`apps/wt_runtime/` 提供独立的 WonderTrader 受管执行控制、共享账户多策略分账、恢复接账与状态投影发布能力，不依赖观衡 Web 工作台运行。

## 核心入口与模块边界

- **安装与运行**：独立构建为 Python wheel 安装；与观衡只读工作台通过配置好的私有状态目录解耦，关闭观衡不影响交易与行情服务。
- **模块说明**：[独立运行体宿主模块](../../docs/modules/wt-runtime-owner.md)
- **关键契约**：
  - [同账户策略份额归属规格](../../docs/specs/account-strategy-allocation.md)
  - [执行故障核查与分级容错规格](../../docs/specs/execution-fault-recovery.md)
  - [存储路径配置与恢复契约](../../docs/specs/storage-path-configuration.md)

## 历史源码闭包

- `source_closures/` 的保留数量与清理规范见 [文档与闭包规范](../../docs/development/documentation.md#运行时历史源码闭包保留规则)。
- 当前保留版本：[0.1.0a18+workingorders.2](source_closures/0.1.0a18+workingorders.2/README.md)。
