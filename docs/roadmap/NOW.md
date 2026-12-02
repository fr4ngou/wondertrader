# 当前工作焦点

- **待确认集成**：在独立 worktree 中完成四阶段去冗余、四级容错治理（含 `QmtHostEndpoint` 与 `StandardQmtTrader` 隔离修复）、注释清理与文档整合；等待用户确认合入本地 `master`。
- **生产待观察项**：
  1. 模拟账户在自然交易时段的完整成交、当前逐笔费用最终结算及撤单状态流转验证；
  2. 全 A 日频市净率历史缺口在外部源可用后按日更节奏继续补齐；
  3. 后续发布切换严格遵循 [发布规范](../runbooks/release.md) 与 [存储恢复手册](../runbooks/storage-lifecycle.md)。
