# 策略目录与版本选择

类型：功能规格。观衡工作台 `/strategies` 页面与回测入口统一采用只读策略目录，从运行结果与已归档回测中动态聚合展示，不在此提供在线参数修改或写回交易配置的能力。

## 接口与版本约定

- **目录接口**：`GET /v1/ui/strategy-catalog`（schema `guanheng.strategy-catalog.v1`）只读返回 `strategy_id`、`strategy_version`、`display_name`、`description` 与 `historical_versions`，拒绝非只读输入。
- **策略切换与隔离**：页面使用 `strategy=id@version` 标识选择；切换策略时清除原有主报告/对比报告，严格核对运行详情接口返回的策略 ID 与版本，防止跨实例错位展示。
- **版本规则**：登记使用语义版本与预发布标记（如 `aN`/`bN`/`rcN`）；保留历史正式版本供回测对比，研究策略验证入口见 [策略与回测开发流程](../development/workflow.md#策略开发与回测交付)。
