# 上游更新操作手册

类型：操作手册。规范 WonderTrader 上游仓库跟踪、独立 worktree 三方合并、核心差异复核与集成步骤。

## 标准流程

1. **前置核对**：确认本地 `master` 干净，记录上次已吸收上游提交（`<OLD_UPSTREAM>`）与候选上游提交（`<NEW_UPSTREAM>`）；使用完整提交祖先（若浅克隆先补齐历史）。
2. **隔离合并**：从已核对主干创建独立 `codex/upstream-<标识>` worktree，执行 `git merge --no-ff --no-commit <NEW_UPSTREAM>`，按三方业务语义解决冲突，对照 [上游差异登记](../maintenance/upstream-overrides.md) 评估保留或退出的修改项。
3. **验证与集成**：运行 [测试手册](testing.md) 与 [本地 CI](local-ci.md) 覆盖受影响 C++/Python/E2E 全链路，禁止仅凭“无文本冲突”宣布通过；取得用户明确授权后保留上游祖先合并入本地 `master`。
