# 观衡工作台与只读观察后端

源码目录：`apps/guanheng/guanheng_app/`、`apps/guanheng/console/`、`packages/observer-read-side/`。提供独立于交易运行的只读分析平台与个人自选管理服务。

## 核心职责

- **交易与展示彻底解耦**：观衡仅以只读方式消费运行时发布快照、历史归档与账户只读投影；关闭、重启或升级观衡不影响 WonderTrader 行情采集与策略交易运行。
- **后台读侧（`guanheng_app`）**：基于 FastAPI 提供总览、行情、市场观察、策略、回测、账户与交易记录接口，使用有界读池与只读缓存，部分数据缺失时降级展示其余可用字段与具体原因。
- **前端工作台（`console`）**：基于 React、Vite、Apache ECharts 与 Dockview 构建桌面/移动端自适应布局，详细视觉qa基线见 [design-qa.md](../../apps/guanheng/console/design-qa.md)。
- **只读运行体包（`packages/observer-read-side`）**：向展示后端提供独立隔离的策略状态与分账归属只读投影解析，不持有写权限或执行命令入口。

### 行情页直连 QMT Proxy

观衡行情页可通过显式连接使用 QMT Proxy。观衡 Web 后端持有独立的只读行情连接，策略的运行、停止及 WT 状态读取与这条连接独立。最新报价按选中的证券调用 `GetSnapshot`，使用 QMT 报价原时点和买卖盘。历史使用 `QueryBars`，只读 QMT 已具备的历史，分页沿同一次来源版本。展示 1 分钟、5 分钟和日线，周线及月线按上海交易日期聚合日线。缺数据、无配对访问权限和服务不可达各自提示，页面保留可用报价或图表。历史窗口限定在已配置的沪深日历内，当前查询窗口之外的日期可按日期或向前翻页读取。现有 WT HTTP 行情配置继续被原部署使用。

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

每次运维读取按 CURRENT 的控制代和实例定位 status，再查询本机运行进程和组件 PID。配置摘要沿用 WT 已发布值。组内 `services` 逐项给出公开服务名、有效状态、就绪标志、运行进程存活结果和各组件的脱敏问题。故障或未就绪的发布、进程失活、缺少必需 PID、状态无法读取均进入 `faulted_services`。业务仍就绪且仅诊断降级的服务进入 `degraded_services`。`counts` 汇总总数、就绪、故障和降级数。进程存活说明这一刻该 PID 存在，行情新鲜度沿行情事实核实。

WT 控制结果中的 `runtime_pid` 来自 status 根字段 `pid`。观衡只公开 `pid_alive`，为 `false` 表示已核实退出，为 `null` 表示缺 PID 或存活未知。宿主内分析窗口沿宿主 PID 核验。组件发布的 `warning_codes` 接受 `output_truncated`、`pipe_read_degraded`、`unrecognized_structured_line`，组内 `issues` 仅返回安全的 `code` 和中文 `label`。只有旧 `error_code` 的发布继续显示原故障。清单中的未知名称显示为“WT 服务”及其序号，状态页按既有 15 秒刷新周期重读，也可手动刷新。

### QMT Proxy 与 wtpy 只读通道

运行侧可分别向专用公开目录发布标准 CURRENT 和状态文件，观衡通过原有实例清单加载。在「系统状态」中，Proxy 服务表示 gRPC 正在监听，Agent 共享内存表示已完成本代握手，交易回报源追平表示 Proxy 已采集到来源末尾且仍在有效期内。wtpy 只读交易通道由 WT 的通道就绪和断开回调报告。每项事实独立；页面不会据此推断行情已更新、客户端已收到某笔成交或账户可以下单。

Windows 观衡运行包可独立采集 QMT Proxy 的资金、持仓、当日委托及成交。采集进程使用配对凭据，逐组核对来源、账户绑定和分页观测后原子发布快照。Web 仅读快照，按组保留来源时间。空批次显示零条，查询失败或数据超时的批次保持未知。策略归属仍来自 WT 原发布。

Proxy 组件显示本代仍在执行的订阅 RPC 数，在详情中列出各业务最近成功时间。查询成功与收到实际推送分别计时，空闲心跳只说明客户端仍有活动。证书、账户、客户端标识及客户端级别的活动时间只保存在配对私有目录。

发布者每 5 秒刷新。活动状态超过 30 秒未发布，观衡将其列为当前无法核实；终止状态保留原发布。服务组的 PID 检查使用 Web 所在机器，因此该入口适用于同机运维。浏览器可远程访问由该机器提供的既有工作台。运行侧和 Web 服务的配置、命令示例见[QMT 接入手册](../runbooks/qmt-proxy-wtpy.md#在观衡系统状态中查看)。

## 策略观察历史

本地策略观察历史按 WT 发布的运行代、策略版本、分账账本和资金锚点分段。分账切换沿 WT 发布的原锚点接续此前净值和原时点。旧账户发布缺少同口径的账户绑定时，当轮账户成交仅供展示，跨代历史保存已核实同账户的成交。

原观衡历史库的旧行只保存了本地计算的摘要键，缺少重建关联所需的原身份。本地历史保留这些旧行，页面按当前身份积累新观察。策略资金账和 WT 已发布的历史收益仍沿原入口读取。

## 市场观察存储与运行契约

观衡登记 39 个独立任务，由单进程 `guanheng_app.observation.worker` 并发调度。任务按表直写 Parquet，SQLite 记录数据发布状态与任务回执，目录覆盖 26 个看板、85 个数据集。ETF 净申赎、沪深300 ETF 市值占比、券商热度、IPO 供给和市场结构从公开来源及本地观察数据生成，可在没有 WT 的环境独立运行。WT 自有的日线与补充数据采集沿用 `integrations/guanheng/obs_compat`，观衡的全 A 日线类任务可选读现有日线。

- **目录配置**。观衡使用 `GUANHENG_OBSERVATION_ROOT` 指定观察根目录。任务宿主通过 `simple_config.load_config` 读取 JSON。`data_root` 指定任务读写目录，`wt_daily_root` 可选，指向本地全 A 日线目录。相对路径以配置文件父目录为准。`max_workers` 默认 6，`request_timeout_sec` 默认 20 秒。`tasks` 按任务 ID 提供 `enabled`、`interval_sec`、`timeout_sec`，缺省启用并采用任务声明的间隔和时限。
- **现有数据迁移**。向 `simple_store.migrate_legacy_root(old_root, new_root)` 提供旧目录和独立的新目录。迁移读取旧目录的当前发布，将数据集和源表 Parquet 写入 `datasets/`，并生成 `catalog_meta.json` 与 `state.sqlite3`。迁移完成后把观衡读取配置指向新目录。
- **Web 读取**。独立的 `observer-web.py run --config <Web 配置>` 从一份 JSON 启动前台 Uvicorn，使用 `observation_root` 打开观察库。市场观察读侧以只读方式访问 SQLite 和 Parquet，使用目录修订和数据集发布时间去除读取链路的内容哈希。路径解析限制在配置的根目录内。分页游标绑定查询条件、表版本和位置。同表版本过期返回 409，其他表更新期间可继续翻页。导出与图表共享字段和日期筛选。参考图使用数据 URL 或根目录内的相对文件。
- **任务运行**。一个数据目录由一个刷新进程持有，各任务在进程内独立采集和编码 Parquet，表发布与任务回执共用排队的 SQLite 写事务。已取得的日期先写入，缺失日期保留历史值。采集异常或超时写入各自的 `task_runs`。超时后丢弃迟到结果，采集函数返回时释放线程名额。派生任务读取本地 Parquet，缺少输入时保留已发布结果。蚂蚁备用数据写入独立源表，派生任务优先使用主源。
- **更新入口**。执行 `python -B -m guanheng_app.observation.worker --config <任务配置> --daemon`，一个进程按各任务间隔运行。安装后的 `guanheng-observation` 使用同一入口。Ctrl+C 或 SIGTERM 停止派发并等待已运行任务收尾。改用新数据根时可执行 `--migrate-from <旧根> --to <新根>`，然后将 Web 的 `observation_root` 指向新根。

### 独立任务试跑

命令 `python -B -m guanheng_app.observation.worker --config <任务配置> --once --task <任务ID>` 从配置根创建本地观察库。省略 `--task` 可执行一轮全部启用任务。配置根为空时，初始化 26 个看板与 85 个展示数据集的定义。“待接入”看板可只有目录项。已有的目录元数据及用户偏好沿用原文件。单个来源成功的日期可先发布，缺失日期保留旧值，同一任务在 `task_runs` 记录 `partial` 和原因。

- `start_date`、`end_date` 可指定 ISO 日期区间，缺省按各表最近观察日与最近收盘日续接。 `overlap_days` 默认 7 个自然日，重查游标前的迟到或修订记录。更早缺口可用显式日期补采。
- `wt_daily_root` 可指向已有全 A 单日 Parquet 目录，文件名为 ISO 交易日加 `.parquet`。普通日线含 `date`、`code`、`close`、`preclose`、`volume`、`turn`、`tradestatus` 等列。T2108 读取明确为前复权收盘的 `qfq_close`。本地缺日时由相关任务发起公开源请求。
- 蚂蚁备用源沿用受控环境中的 `FINANCIAL_DATA_API_KEY`。乐咕乐股 PB 公开接口要求当日请求值，可通过 `LEGULEGU_REQUEST_TOKEN` 提供，目录和回执只记录失败原因。
- 上海与深圳 ETF 公告、公开券商热度、IPO 供给、中证指数和中债等任务可对单独的临时 `data_root` 试跑。此入口与已部署采集进程的启动方式独立。
