# 观衡工作台与只读观察后端

源码目录：`apps/guanheng/guanheng_app/`、`apps/guanheng/console/`、`packages/observer-read-side/`。提供独立于交易运行的只读分析平台与个人自选管理服务。

## 核心职责

- **交易与展示彻底解耦**：观衡仅以只读方式消费运行时发布快照、历史归档与账户只读投影；关闭、重启或升级观衡不影响 WonderTrader 行情采集与策略交易运行。
- **后台读侧（`guanheng_app`）**：基于 FastAPI 提供总览、行情、市场观察、策略、回测、账户与交易记录接口，使用有界读池与只读缓存，部分数据缺失时降级展示其余可用字段与具体原因。
- **前端工作台（`console`）**：基于 React、Vite、Apache ECharts 与 Dockview 构建桌面/移动端自适应布局，详细视觉qa基线见 [design-qa.md](../../apps/guanheng/console/design-qa.md)。
- **只读运行体包（`packages/observer-read-side`）**：向展示后端提供独立隔离的策略状态与分账归属只读投影解析，不持有写权限或执行命令入口。

## WT 服务组健康状态

`GET /v1/ui/operations/status` 保留 `guanheng.operations.v2` 的主实例字段。`collection` 表示主实例发布的采集组件。跨实例值班看可选的 `service_group`。

观衡启动设置 `wt_instance_catalog`（环境变量 `GUANHENG_WT_INSTANCE_CATALOG`）接收只读实例清单的绝对路径，默认空串，省略服务组投影。沿用 `guanheng.wt-instance-catalog.v1`，七个服务可登记为一个主实例加六个清单成员，也可全部登记在清单中。每个成员用 `label` 和 `wt_current_file` 指定公开名称和 CURRENT 绝对路径，原有固定四字段身份也可使用。清单只指向 WT 公开收据，不需要服务控制配置、环境文件或凭据。

```json
{
  "schema": "guanheng.wt-instance-catalog.v1",
  "instances": [
    {"label": "行情采集", "wt_current_file": "<采集服务公开指针的绝对路径>"},
    {"label": "策略执行", "wt_current_file": "<策略服务公开指针的绝对路径>"}
  ]
}
```

每次运维读取按 CURRENT 的控制代、实例和配置摘要核对 status，再查询本机运行进程和组件 PID。组内 `services` 逐项给出公开服务名、有效状态、就绪标志、运行进程存活结果和各组件的脱敏问题。故障或未就绪的发布、进程失活、缺少必需 PID、收据无法核实均进入 `faulted_services`；业务仍就绪且仅诊断降级的服务进入 `degraded_services`。两份名单互斥。`counts` 汇总本次总数、就绪、故障和降级数。进程存活只说明这一刻该 PID 存在，行情新鲜度沿行情事实核实。

WT 控制结果中的 `runtime_pid` 来自 status 根字段 `pid`。观衡只公开 `pid_alive`，为 `false` 表示已核实退出，为 `null` 表示缺 PID 或存活未知。宿主内分析窗口沿宿主 PID 核验。组件发布的 `warning_codes` 接受 `output_truncated`、`pipe_read_degraded`、`unrecognized_structured_line`，组内 `issues` 仅返回安全的 `code` 和中文 `label`。只有旧 `error_code` 的发布继续显示原故障。清单中的未知名称显示为“WT 服务”及其序号，状态页按既有 15 秒刷新周期重读，也可手动刷新。

## 市场观察 Phase 1 存储与运行契约

WT 日线及补充输入在 `integrations/guanheng/obs_compat` 内保留原采集和读取行为。日线轮包直接打包该闭包。观衡读取入口使用新目录，旧采集服务与离线命令在来源迁移前继续使用旧目录。

- **目录配置**。观衡使用 `GUANHENG_OBSERVATION_ROOT` 指定新根目录。任务宿主用 `simple_config.load_config` 读取明文 JSON。`data_root` 是新目录，`wt_daily_root` 可选，指向 WT 日线读取目录。相对路径以配置文件父目录为准。`max_workers` 默认 6，`request_timeout_sec` 默认 20 秒。`tasks` 按任务 ID 提供 `enabled`、`interval_sec`、`timeout_sec`，缺省启用并沿用任务声明的间隔和采集时限。
- **一次性迁移**。向 `simple_store.migrate_legacy_root(old_root, new_root)` 提供旧目录和独立的新目录。在旧目录读取当前发布的登记资料，将数据集和源表 Parquet 原样写入 `datasets/`，保存 `catalog_meta.json` 与 `state.sqlite3`。迁移成功后把观衡读取配置指向新目录。
- **读取契约**。目录修订随目录元数据更新，数据集版本随该表发布更新，两者都是客户端应原样传回的不透明字符串。分页游标绑定查询条件、数据集版本和位置。同表版本过期返回 409，其他表更新期间可继续翻页。导出与图表共享字段和日期筛选。旧目录的历史发布、原始对象下载和原件链路留在过渡引擎。新目录中的参考图使用数据 URL 或根目录内的相对文件。
- **任务运行**。任务返回自己负责的数据集完整结果，成功后逐表原子替换。采集异常或超时保存独立回执。超时后已运行的 Python 线程会在采集函数返回时退出，本轮迟到结果丢弃，线程名额届时释放。同源本机补齐在挂载已启用任务后返回 202。观衡默认读侧尚无任务挂载，此时返回 503。

## 旧采集引擎的市场观察蚂蚁备用源扩展

市场观察（`guanheng_app/observation`）支持以**主源优先、只读叠加**原则配置蚂蚁金融数据备用源（`ant.bse.pb`、`ant.indices`、`ant.macro`）：

- **只读叠加与主源恢复**：`ant.indices`（`kind: ant_indices`）与 `ant.macro`（`kind: ant_macro`）在定稿阶段仅于内存中生成 `effective_tables` 并对主源缺失日期补齐派生数据集（`overlay_tables` / `overlay_datasets`），不改写持久化原源表，兼容主源 `replace_tables` 全量替换策略；主源恢复后自动优先采用主源。
- **支持范围与映射**：
  - `ant.indices`：通过 `/api/v1/quote/kline-batch` 按最多 10 标的分组拉取 12 个中港核心与结构指数未复权日线，按 CN/HK 交易日历校验 OHLC 并补充 `market.*`、`source.csi_all` 与 `source.market_structure.*`。
  - `ant.macro`：通过单次 `macro_query` 按每段 20 指标拉取 8 组 30 个代码，覆盖 `repo_fixing`、`northbound`（百万元折亿元）、`swap_irs`（9 期限）、`gov10y`、`bond.custody`（亿元折万亿元）、`nfra_insurance`、`marketcap_gdp` 与 `cffex`（总持仓与当月结算价，`front_close` 缺失时安全置空）。
- **无状态幂等补缺与恢复规格**：
  - `ant.indices`、`ant.macro` 与 `ant.bse.pb` 共享一致的简单时间窗计算：每次运行在配置批窗 `[start, end]` 内比对持久化备份表已有数据，只向蚂蚁接口请求当前仍缺失的标的/日期（或结构正成交额）与已闭合低频报告期；全零缺口则不发起网络请求。
  - 若多块或双市场/日低频分批执行期间后续批次触及预算上限（`collection_budget_exhausted` / `request_budget_exceeded` / `capture_budget_exceeded` / `decode_budget_exceeded`），已取得的部分批次仍保留入表并按剩余缺失数量记为 `partial`（`ant_indices_history_incomplete` / `ant_macro_history_incomplete`），下次刷新直接重算剩余缺口幂等续补，不持久化复杂多级游标、隔离队列或核销状态机；任何残余旧快照游标字段在发布新快照时一并清理。
  - 主源叠加恢复继续依赖 `ant_macro_overlay_dates`：每次采集启动前移除可重算的叠加日期行，使主源推进游标时仅见真实主源数据；原持久化 `source_tables` 始终保持主源纯净，待定稿阶段再生成只读 `effective_tables` 并精确登记血缘。
- **容量限制、状态公开与部署边界**：来源清单上限 41 个（非蚂蚁源 ≤ 38、核心源 ≤ 32，每种蚂蚁备用类型最多 1 个）；调度心跳按配置公开 `ant_bse_pb_enabled`、`ant_indices_enabled`、`ant_macro_enabled`，工作台「更新与数据缺口」页及错误翻译同步展示。该能力全部内聚于观衡应用与观察配置文件，发布或回退仅需重启观衡，不影响 WonderTrader 行情采集或策略交易进程。
