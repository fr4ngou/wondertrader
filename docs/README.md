# 文档任务路由

文档遵循“单一真相源、结论先行、Git 历史存过程档案”。所有规范与入口均从本页可达，新增或重构文档后运行 `python -B scripts/project.py check` 校验索引完整性。

## 导航入口

| 我要做什么 | 必读入口 | 相关文档 |
|---|---|---|
| **了解现状与近期变更** | [当前事实](roadmap/CURRENT.md)、[变更记录](CHANGELOG.md) | [当前目标](roadmap/TARGET.md)、[当前工作](roadmap/NOW.md)、[系统目标](product/brief.md) |
| **日常开发与代码规范** | [开发流程](development/workflow.md)、[代码规范](development/coding.md) | [验证规范](development/verification.md)、[注释规范](development/comments.md)、[方案规范](development/design.md)、[文档与闭包规范](development/documentation.md) |
| **复用框架与前端参考** | [WonderTrader 能力目录](development/wondertrader-capabilities.md)、[复用规则](development/wondertrader-reuse.md) | [项目工具与技能](development/skills.md)、[前端开源参考](development/observer-frontend-references.md)、[上游规范](development/upstream.md) |
| **系统架构与决策** | [系统架构总览](architecture/overview.md)、[架构索引](architecture/README.md) | [WonderTrader 原生框架](architecture/wondertrader-framework.md)、`docs/architecture/adr/` |
| **模块边界与接口** | [模块目录](modules/README.md) | [独立运行体](modules/wt-runtime-owner.md)、[交易执行](modules/execution.md)、[行情日线](modules/market-data.md)、[策略运行](modules/strategy-runtime.md)、[观衡平台](modules/observer-platform.md)、[市场观察迁移和试跑](modules/observer-platform.md#市场观察存储与运行契约)、[原生能力地图](modules/wondertrader-capabilities.md) |
| **功能规格与契约** | [核心规格索引](specs/README.md) | [存储配置](specs/storage-path-configuration.md)、[私有持久化](specs/wt-private-persistence.md)、[多策略分账](specs/account-strategy-allocation.md)、[故障分级恢复](specs/execution-fault-recovery.md)、[受管退出](specs/native-cta-shutdown.md)、[发布与上游](specs/native-release-and-upstream.md)、[策略目录](specs/strategy-catalog.md)、[本地 CI](specs/local-continuous-integration.md) |
| **运行 wtpy 策略回测** | [策略目录及归档说明](../strategies/README.md) | [八 ETF 本地历史](../strategies/strategy_v1_wtpy/macos-local-history.md)、[原版共振](../strategies/strategy_original/README.md) |
| **部署 Windows QMT** | [QMT 新机接入](runbooks/qmt-connection-onboarding.md) | [独立 QMT 配对](specs/wt-private-persistence.md#独立-qmt-配对) |
| **构建、测试、发布与运维** | [Windows 从克隆到打包](runbooks/windows-packaging.md)、[构建手册](runbooks/build.md)、[本地 CI 手册](runbooks/local-ci.md) | [测试手册](runbooks/testing.md)、[运行时与回测](runbooks/runtime-operations.md)、[存储与系统恢复](runbooks/storage-lifecycle.md)、[发布规范](runbooks/release.md)、[上游更新](runbooks/upstream-updates.md)、[故障处理](runbooks/incidents.md) |
| **复盘与上游差异台账** | [故障复盘索引](incidents/README.md)、[上游差异登记](maintenance/upstream-overrides.md) | — |
