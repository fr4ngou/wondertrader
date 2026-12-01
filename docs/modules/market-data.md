# 行情与日线数据

源码目录：`packages/unified-daily-data/`、`packages/native-analysis-core/`、`apps/analysis_window_producer/`、`connectors/qmt_shm/`、`config/native-data-variants/`。承担行情接收、历史日线/分钟补齐、分析窗口发布、共享内存行情连接与原生存储落盘。

## 核心子模块

- **`QmtPollingParser` / `QmtHostEndpoint`（`config/native-data-variants/parser_retained_v6/`）**：负责可恢复 HTTP 行情轮询。单条行情快照异常记录原因并跳过，继续处理同批其余证券；空回执（提交前）远端 HTTP 超时（`qmt_http_remote_timeout`）返回 `Pending` 并在下轮重连，不再误停整条接收链路。
- **`packages/unified-daily-data/`**：统一每日收盘后全市场（沪深北股票、ETF 与指数）日线维护、缓存读取与权威发布，区分缺数据等待与读取故障。
- **`packages/native-analysis-core/` & `connectors/qmt_shm/`**：分钟连续补齐、分析数据聚合及 QMT Windows 命名共享内存传输宿主/客户端组件。
- **`apps/analysis_window_producer/`（分析窗口与辅助快照边界）**：
  - 消费主行情与可选 `auxiliary_directory` / 只读 `auxiliary_seed_directory` / 核定官方历史快照 `auxiliary_history_snapshot`（`{path, sha256}`）。
  - 实时模式保留真实 `received_at` 时钟，研究模式独立配置并由消费者严格拒绝流入实盘分析窗口。
  - 官方快照按完整事实键优先且仅补当前缺口，不得以旧快照覆盖持续来源错误；窗口发布文件滚动（`received_at > decision_cutoff`）降级等待下轮重读，真实未来数据越界硬拦截。
