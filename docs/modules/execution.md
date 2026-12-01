# 交易与执行接入

源码目录：`src/TraderQMT/`、`src/GuanhengExecution/`、`integrations/wondertrader_execution/`。提供基于命名共享内存与签名 HTTP 边界的 QMT 交易插件、执行宿主适配器及订单生命周期隔离逻辑。

## 关键边界与容错设计

1. **`StandardQmtTrader`（`src/TraderQMT/StandardQmtTrader.cpp`）**：
   - **前置无状态参数拦截**：`orderAction` 在进入全局异常保护块（`hard_fault`/`writes_blocked`）之前，直接拦截非法动作标识（非 `WAF_CANCEL`/非 `BT_CASH`）或空 `entrust_id`/`broker` 参数并返回 `StandardQmtInvalid`，避免单个错误撤单请求误熔断整个健康交易通道。
   - **状态核验与未知结果保护**：订单身份映射矛盾与并发入队失败仍严格故障关闭；已提交但结果未知的请求按原命令身份核查，绝不盲目重发。
2. **宿主与查询权威（`src/GuanhengExecution/`）**：执行宿主绑定 `query_first` 订单同步模式，撤单返回或业务错误通知后触发完整订单与持仓/资金复查；未知终端错误立即阻断新增写入并保留退网前诊断接口。
3. **验证入口**：见 [标准交易链端到端验证](../../tests/integration/qmt_broker_context/README.md) 与 [本地 CI 手册](../runbooks/local-ci.md)。
