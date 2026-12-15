# 独立 QMT SHM Host

内部私有终端外 Host 支持包，运行于 Python 3.10+（正式发行统一使用 Python 3.12）。Host / Agent 按冻结清单与会话配置配对，提供 Windows 命名共享内存传输、配对模板渲染（`pair.py` / `memory_runtime.py`）与 Windows 私有目录 ACL 工具（`private_files.py`）。

- **读取与回收模型**：共用封闭 `read_capabilities` 准入。`full_tick-only` 使用 v1 profile，历史查询显式选择 v2 profile 与各操作预算，账户读取使用 v3，混合交易通道使用 v4。启用 `read_retention` 时通过票据身份与消费确认回收已完成的只读责任；未知、执行中及金融命令状态保留原责任。
- **交易日志与配对准入**：`trading_journal.HostTradingJournal` 与 `trade_bootstrap.py` 提供基于独占 SQLite owner 的底层命令状态机与交易配置准入校验；在正式网关中，QMT Proxy 通过 [shm/channel.py](../../../src/QmtAdapters/shm/channel.py) 复用本包的共享内存传输、会话握手与私有文件保护，并在 [proxy/trades.py](../../../src/QmtAdapters/proxy/trades.py) 之上实现双账本路由（`trade_paper.sqlite3` / `trade_qmt.sqlite3`）、五元组交易身份校验与可重放事件流。
- **来源与验证**：包内 `_provenance.py` 保存固定来源摘要并保留原版权头；内部迁入不推断公开再分发许可。架构边界、部署步骤与离线回归测试见 [系统设计](../../../docs/system-design.md)、[部署与验证](../../../docs/qmt-setup.md) 及 [QMT 离线接口回归](../../../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)。
