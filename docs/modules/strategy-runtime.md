# 策略与数量执行

源码目录：`apps/guanheng/strategy_core/`、`strategy_v1/`、`strategy_native/`、`strategy_original/`。实现纯粹确定性策略计算核心、可恢复状态模型与资金约束下的整数份额规划器。

## 策略编写入口

1. 先按 [WonderTrader 能力与复用规范](../development/wondertrader-reuse.md) 确认目标接口与回测范围。
2. 新策略或调优迭代在独立研究目录配合 `WtBtRunner` / `WtBtSnooper` 完成回测（操作见 [运行时与回测操作手册](../runbooks/runtime-operations.md#研究回测与查看)），确认满意即可按配置部署，无需新增多余人工审批流程。
3. **职责分离**：
   - `strategy_core`：通用标准化契约、规范编码与防未来函数校验。
   - `strategy_v1` / `strategy_original`：策略信号逻辑，只输出纯粹经济目标与退出条件，禁止访问磁盘、网络、柜台状态或本地时间。
   - `strategy_native`：结合真实可用资金、未完挂单与费用上界预留，计算可提交目标份额与分阶段退出向量。
