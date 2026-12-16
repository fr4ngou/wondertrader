# 观衡交易系统设计

策略在 WonderTrader 中运行，QMT 提供券商行情和交易通道，观衡用来查看运行状态、账户和回测结果。三者可以分开部署。比如关掉策略后，只要 QMT 和 Proxy 还在运行，观衡仍能查询行情和账户。

## 一笔数据怎样到达策略

以沪深 ETF 为例，在线策略收到的 Tick 来自 WT 的 Parser，成交回报来自 Trader。两个插件共用 C++ SDK，与 QMT Proxy 通信。Proxy 和 Agent 运行在同一台 Windows 机器上，Agent 在 QMT 的 Python 模型里调用终端接口。策略所在的机器只需能访问 Proxy 的 gRPC 地址。

```mermaid
flowchart LR
    subgraph runtime["策略进程 · Windows 或 Linux x64"]
        S["wtpy 策略"] <--> W["WT 在线引擎"]
        W <--> P["ParserQmtProxy<br/>实时行情"]
        W <--> T["TraderQmtProxy<br/>委托、成交、账户"]
        P <--> SDK["C++ SDK"]
        T <--> SDK
        W --> L["Python 历史加载器"]
        L --> PY["Python SDK"]
    end
    subgraph terminal["QMT 所在的 Windows 机器"]
        X["QMT Proxy"] <-->|共享内存| A["QMT 中运行的 Agent"]
        A <--> Q["QMT 行情与柜台接口"]
    end
    SDK <-->|gRPC / mTLS| X
    PY -->|QueryBars| X
```

Python 通过 pip 安装的 wtpy 加载随包提供的 WT 内核。在线入口用 `WtEngine` 和 `WtPorter`，回测入口用 `WtBtEngine` 和 `WtBtPorter`。对接 QMT 需要构建的三个动态库是 `ParserQmtProxy`、`TraderQmtProxy` 和 `QmtProxySdk`。历史加载器是一个 Python 对象，在启动引擎时注册。Windows 使用 DLL，Linux 使用 SO，两端使用相同的 Proxy 协议。[插件构建定义](../src/QmtAdapters/CMakeLists.txt) · [协议](../proto/qmt/proxy/v1/)

| | 在线运行（实盘或仿真） | 历史回测 |
|---|---|---|
| 行情从哪里来 | Parser 把 QMT 推送的 Tick 交给 WT；CTA 主周期历史从本地 `.dmb` / `.dsb` 读取 | 回放器按历史时间推进，读取本地发布的 DSB 或示例配置的样本数据 |
| 策略如何交易 | 原生模式由 CTA 执行器或 HFT 经 Trader 交易；本地仿真分账模式由 Python 分账协调器经 SDK 合单交易 | 同一策略使用相应的 CTA 或 HFT 回测引擎，资金、持仓和成交由 WT 模拟 |
| 需要哪些 QMT 组件 | 按模式配置 Parser、Trader / Python SDK 与本地行情目录；仿真或实盘取决于业务 Proxy 当前生效的交易路由 | 读取本地 DSB 或随包样本离线运行；自定义研究策略按需注册 Python 加载器直查 Proxy |

[策略示例](../strategies/wtpy_demos/README.md)里的 CTA 和 HFT 分别共用一份在线与回测策略代码。在线实时行情、交易经过业务 QMT Proxy，CTA 正式在线与回测统一读取本地盘中与归档行情（`wt_local`）。HFT 在线按股票或 ETF 的交易单位和可卖数量运行，离线回测使用 IF 股指期货逐笔样本。

## 历史 K 线从哪里读

WT 进程里已经加载的 K 线、WT 本地数据目录，以及 QMT 终端下载的历史，是三个不同的地方。回测可配置 CSV 或 WT 压缩历史文件，在线 Reader 可以从 WT 的历史文件和盘中数据文件取数。Python 加载器提供的是另一个数据入口，由引擎决定何时调用。

图中两条路径可以在同一份 CTA 策略中使用。一条让 WT 准备主周期并调度策略，另一条适合“这一轮计算必须拿到最近 60 根已闭合 K 线”的场合。

```mermaid
flowchart TB
    subgraph preload["引擎请求历史 · 在线与回测都可注册"]
        WT["WT 准备历史序列"] -->|引擎触发加载回调| L["QmtHistoryLoader"]
        L --> P["向 Proxy 查询预加载区间"]
        P --> F["加载器通过 feeder 把 K 线交给 WT"]
    end
    subgraph window["策略请求固定根数 · 以 60 根为例"]
        H["策略调用 history.get_bars"] --> R["先调用 context.stra_get_bars"]
        R --> V{"返回的时间戳与交易日历推算的<br/>最近 60 个已闭合周期一致？"}
        V -->|一致| OK["返回 WT 数据"]
        V -->|不足、过期或有缺口| B["向 Proxy 重读目标时间窗口"]
        B --> CH["校验时间戳、根数和覆盖范围"]
        CH --> RET["向策略返回 bars 和 complete"]
    end
```

例如，策略先向 WT 要 20 根，过一会儿又要 60 根。WT 可能直接从内存返回原来的 20 根，Python 加载器这次没有收到回调。需要完整窗口的策略可以调用 `history.get_bars(context, code, 'd1', 60, history_start=...)`。这个方法先读 WT，再向 Proxy 查询交易日历。若 60 个时间戳都吻合，就省去一次 `QueryBars`；若只拿到 20 根，它会从 QMT 重读整个目标窗口。这样返回的价格来自同一来源。补查结果直接交给这次计算，WT 内存里原有的序列仍由引擎管理。[查询实现](../src/QmtAdapters/history/bars.py) · [WT 加载器](../src/QmtAdapters/history/wtpy_loader.py)

实盘按策略当前交易时间判断一根线是否收完，回测按回放时钟判断。例如回放到 14:50，当天的日线要等到 15:00 才能参与计算。分钟线按沪深连续竞价时段推算，午休不会被当成缺口。固定根数接口支持不复权的 `m1`、`m5` 和 `d1`。如果可见区间太短、遇到停牌缺线或 QMT 报告缺口，调用方要看 `complete` 再决定是否计算。加载回调里的查询错误可从 `loader.failures` 检查。

观衡、CTA 实盘和回测通过同一个 `QueryBars` 查询 QMT 历史。Proxy 先查终端缓存，只有发现已闭合 K 线有缺口、配对支持该周期下载且当前客户端有补数权限时，才让 Agent 一次下载从首个到最后一个缺口的区间并重读。没有下载权限或配对不支持该周期下载时，查询仍返回缓存和缺口。续页读取首次查询固定的结果。Proxy 忽略旧客户端的请求补数标记，原加载器环境变量 `QMT_HISTORY_ALLOW_DOWNLOAD_IF_MISSING` 和策略配置 `allow_download_if_missing` 已停用。升级时仍需仅读缓存的客户端应使用未获历史下载授权的证书。

正式 CTA 策略（如八 ETF 共振与受管 CTA 示例）的在线与回测默认采用 `wt_local` 模式，直接消费独立全推采集通道发布的本地盘中 `.dmb`、正式原价 `.dsb` 与盘前同步的 `factors/adjfactors.json`；自定义研究脚本或直查场景也可注册 Python `QmtHistoryLoader`，通过 `stra_get_bars` 触发外部回调从 Proxy 拉取区间数据（若仍有缺口则记录失败，避免将残缺区间写入 WT 缓存）。复权研究可单独使用区间查询接口指定复权方式；需要重复核对结果时，还应固定数据和复权基准。

## 账户、交易权限和重连

Proxy 按客户端证书识别连接，按账户绑定确定允许访问的资金账户。多个客户端订阅同一证券时，各自持有订阅号，Proxy 汇总它们的需求。一个客户端退订，仍有其他订阅者的证券会继续接收行情。[客户端登记与订阅恢复](../src/QmtAdapters/sdk/README.md)

Trader 首次登录时先读取资金、持仓、委托和成交。四项数据读齐，WT 才能建立账户初始状态。账户可查、通道就绪和允许下单是三个不同的判断。发送新委托还要满足策略部署的写入开关、当前客户端证书的 `writes_enabled` 写授权、Proxy 路由已确认提交（`route_committed`）以及五元组交易身份一致，Trader 也要核对未决命令并追平回报流。

交易请求超时后，Trader 按原命令标识查结果。跨交易日、交易回报断档，或者已发布的委托后来才确认归属时，Trader 使通道退出就绪状态。此时应启动新的 WT 进程，重新从柜台读取账户基线，避免在原持仓上重复累计。[Trader 实现](../src/QmtAdapters/trader/LiveTrader.cpp)

### 本地仿真券商与策略分账

业务配对可在不重装 QMT Agent 的前提下运行时切换「本地仿真撮合（`local_paper`）」与「直连 QMT 柜台（`qmt_counter`）」两套物理隔离的 SQLite 账本（`trade_paper.sqlite3` / `trade_qmt.sqlite3`），策略侧沿用同一套交易与回报 RPC。本地仿真路由下，`PaperRouteChannelGuard` 物理阻断交易指令进入 QMT 终端，Proxy 的行情服务将未完成委托涉及的标的并入订阅集合，再把新 Tick 交给 `PaperBroker` 撮合。行情链路断开时，已受理的委托留在本地仿真账本，真实柜台没有接管路径。

委托受理、冻结、模拟成交、费用和该笔回报使用同一个交易日志事务。重启时从未完成委托恢复订阅，客户端按原游标续读回报。重置是本地仿真账本操作：停机后先归档 SQLite 快照并生成新的 `paper_ledger_generation`，再在一个事务中应用新参数、清理持仓、挂单、成交及回报游标；命令收据和去重记录按代际隔离。在本地仿真路由之上，单策略或多 CTA 组合还可启用[策略资金与持仓分账](strategy-allocation-design.md)，共用整数厘 `AccountLedger` 规则为每位成员独立核算资金、持仓批次与盈亏。操作步骤见[本地仿真券商](qmt-setup.md#本地仿真券商)。

## 观衡如何启动和接管服务

启动器守护 Guanheng Server，后者在同一个 FastAPI 应用中提供业务页面、管理接口和服务守护。在服务器本机通过启动器或回环地址打开 Web，使用观衡用户名和密码登录后即可进入「系统管理」。日常配置见 [`guanheng.json` 字段说明](../apps/guanheng_manager/README.md)。

| 操作 | 影响范围 |
| --- | --- |
| 关闭浏览器或启动器窗口 | 服务继续运行，启动器留在托盘 |
| 在 Web 停止基础服务 | 核对活动后停止采集、市场观察和 WtMonSvr，保留 Server |
| 在启动器停止 Server | Web 暂时不可用，三个独立服务继续运行，守护暂停 |
| 再次启动 Server | 核对 PID 和进程创建时间后接管，身份不明时不重复启动 |
| 需要全部停机 | 先从 Web 停止基础服务，确认完成后再从托盘退出启动器 |

QMT Proxy 管理器负责上游网关和配对。上述操作不会停止券商终端或 QMT Proxy。

## 观衡页面读谁的数据

```mermaid
flowchart LR
    M["WtMonSvr"] -->|策略组、通道登记、策略成交| G["观衡"]
    Q["QMT Proxy"] -->|行情、历史 K 线与只读账户查询| G
    BT["WtBtEngine 输出原生 CSV"] --> I["build/backtests 中的独立运行目录"]
    I -->|资金曲线、逐笔成交等| G
```

看“策略有没有运行”，读 WtMonSvr 对该策略组的进程观察。没有登记对应 WatchDog 观察项时，页面显示“未监测”。通道列表说明组里登记了哪些通道，是否已就绪以 WT 回调为准。看“账户现在有多少资金和持仓”，由观衡后端用行情的只读连接向业务 Proxy 查询。账户缓存按 Proxy 进程与路由代际隔离，路由切换期间暂不展示旧账本。账户成交和某个策略发布的成交各有来源，页面分别展示。[监控接口](../apps/guanheng/guanheng_app/native_wt_monitor.py) · [账户查询](../apps/guanheng/guanheng_app/qmt_account_observation.py)

每次回测的原件保存在 `build/backtests/<策略名>/<运行编号>/`。运行编号记录回测机器的本地启动时间。观衡在同一策略版本下按启动时间倒序列出报告，同时显示回测覆盖的历史区间。旧结果继续原地读取，缺少启动时间的报告排在有时间的报告之后。观衡直接扫描这些目录，用 CSV 表头区分 CTA 和 HFT；原有带收据的归档也可以读取。未记录本金时页面显示净盈亏。行情页则直接用只读客户端访问 Proxy，所以停止策略不会切断页面查询。[原生回测读取](../apps/guanheng/guanheng_app/wtpy_native_results.py) · [行情查询](../apps/guanheng/guanheng_app/qmt_market.py)

构建插件、安装 Agent、连接观衡和运行回归的步骤见[部署与验证](qmt-setup.md)。


### 页面发起回测与策略组启停

回测页用本机配置的 wtpy 解释器启动工程内登记的回测脚本，每次提交携带独立请求编号；重复提交同一编号只查询原任务。子进程成功发布归档后，页面按该任务的回执打开具体报告。策略和起止日期是浏览器可以提交的业务参数。解释器、脚本和 QMT 客户端材料由服务端决定。

在线策略页通过当前实例的 WtMonSvr 请求启动或停止指定组合。组合编号必须与页面显示及服务端绑定一致；启停使用 WatchDog 已登记的进程配置。仿真和实盘账户仍由 QMT 与 Proxy 配对决定，启动操作不会更改配对。已有只读监控配置可继续使用。控制请求只接受本机同源页面，超时后重新读取状态。
