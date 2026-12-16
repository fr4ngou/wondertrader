# 独立 QMT SHM Agent

内部私有标准库包，运行于 QMT 终端内置 Python 3.6.8+。受管入口在原策略线程执行显式准入的 `market.full_tick`、`market.history_1m` 和 `account.trade_detail`，保持原认证 Session / SHM / base-control 及有界关闭语义。`full_tick-only` 使用 v1 profile，历史使用 v2，账户使用 v3 完整 descriptor，混合读写使用 v4，能力组合必须与 Host / Proxy 同版配对。

内存模式使用已冻结依赖闭包与 `builtin-shm`（由 [pair.py](../../../src/QmtAdapters/proxy/pair.py) 渲染生成并可通过「原地更新配对」升级）；终端内不读取外部包、配置或数据库，不建立网络连接。外部 Host / Proxy 拥有通信日志、mTLS gRPC 服务及持久回执。队列或容量满时拒绝新工作并标记缺口，原终态保留，不自动静默丢弃。

省略 `read_retention` 保持默认保留语义。显式启用后，源端按 `ControlPeer` ACK 交接确定完成责任；未知和运行中状态继续保留。SDK 调用仍在 QMT 策略主线程单定时器内串行执行，`retention_status` 提供纯内存计数。

- `trading_kernel.py`：提供策略主线程交易执行内核，显式注入终端 SDK 与固定账户规则，默认禁写（仅 `writes_enabled=true` 的业务配对注入 `passorder` / `cancel`），提供同会话重复抑制和 `unknown` 结果隔离；不持有金融账本，跨重启对账由 Proxy 与客户端负责。已由 [agent/trade.py](../../../src/QmtAdapters/agent/trade.py) 正式接入。
- `trading_contract.py` 与 `trade_events.py`：Host / Agent 共用的账户绑定、命令参数与 SDK 调用结果校验契约，以及有界交易回报缓冲（处理并发完成、连续发布、交付确认与 sticky gap）。已由 [agent/trade.py](../../../src/QmtAdapters/agent/trade.py) 与 [proxy/trades.py](../../../src/QmtAdapters/proxy/trades.py) 正式装配。
- `trade_clock.py`、`control2` 与 `trading_configuration.py`：提供同次 Windows 启动单调毫秒时钟、交易控制消息扩展与 `read-profile.v4` 联合额度校验；公开视图排除 `secret`、`trade_binding` 与 `writes_enabled`。整体链路设计与部署验收见 [系统设计](../../../docs/system-design.md) 与 [部署与验证](../../../docs/qmt-setup.md)。
- `_provenance.py`：保存固定来源摘要并保留原版权头；内部迁入不推断公开再分发许可。
