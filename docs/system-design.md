# 观衡交易系统设计

策略在 WonderTrader 中运行，QMT 提供券商行情和交易通道，观衡用来查看运行状态、账户和回测结果。三者可以分开部署。比如关掉策略后，只要 QMT 和 Proxy 还在运行，观衡仍能查询行情和账户。

## 一笔数据怎样到达策略

以沪深 ETF 的原生执行模式为例，在线策略收到的 Tick 来自 WT 的 Parser，成交回报来自 Trader。两个插件共用 C++ SDK，与 QMT Proxy 通信。Proxy 和 Agent 运行在同一台 Windows 机器上，Agent 在 QMT 的 Python 模型里调用终端接口。在线策略还须能访问与 QuoteFactory 共用的行情根目录。

```mermaid
flowchart LR
    subgraph runtime["策略进程 · Windows 或 Linux x64"]
        S["wtpy 策略"] <--> W["WT 在线引擎"]
        W <--> P["ParserQmtProxy<br/>实时行情"]
        W <--> T["TraderQmtProxy<br/>委托、成交、账户"]
        P <--> SDK["C++ SDK"]
        T --> SDK
        L["本地 history/his 与 history/rt"] --> W
    end
    subgraph terminal["QMT 所在的 Windows 机器"]
        X["QMT Proxy"] <-->|共享内存| A["QMT 中运行的 Agent"]
        A <--> Q["QMT 行情与柜台接口"]
    end
    SDK <-->|gRPC / mTLS| X
```

Python 使用[工程版 wtpy](wt-native-build.md)，封装来自固定版本，WT 内核与 QMT 组件由同一份源码构建。在线入口用 `WtEngine` 和 `WtPorter`，回测入口用 `WtBtEngine` 和 `WtBtPorter`。对接 QMT 需要构建的三个动态库是 `ParserQmtProxy`、`TraderQmtProxy` 和 `QmtProxySdk`。在线策略只读本地 K 线。Windows 使用 DLL，Linux 使用 SO，两端使用相同的 Proxy 协议。[插件构建定义](../src/QmtAdapters/CMakeLists.txt) · [协议](../proto/qmt/proxy/v1/)

| | 在线运行（实盘或仿真） | 历史回测 |
|---|---|---|
| 行情从哪里来 | Parser 把 QMT 推送的 Tick 交给 WT；CTA、HFT 查内存和本地 `.dsb` / `.dmb`，缺行时按实际记录向前取 | 回放器按历史时间推进，读取本地发布的 DSB 或示例配置的样本数据 |
| 策略如何交易 | 原生模式由 CTA 执行器或 HFT 经 Trader 交易。CTA 分账模式由 Python 分账协调器经 SDK 合单交易，支持仿真或 QMT 柜台 | 同一策略使用相应的 CTA 或 HFT 回测引擎，资金、持仓和成交由 WT 模拟 |
| 需要哪些 QMT 组件 | 按模式配置 Parser、Trader / Python SDK 与本地行情目录；仿真或实盘取决于业务 Proxy 当前生效的交易路由 | 读取本地 DSB 或随包样本离线运行，无需 QMT |

[策略示例](../strategies/wtpy_demos/README.md)里的 CTA 和 HFT 分别共用一份在线与回测策略代码。在线实时行情、交易经过业务 QMT Proxy，在线取线只读本地数据，正式 CTA 回测只读本地归档。HFT 在线按股票或 ETF 的交易单位和可卖数量运行，离线回测使用 IF 股指期货逐笔样本。

## 历史 K 线从哪里读

### CTA 与 HFT 在线取线

通用 CTA、HFT 经 [WtDtMgr](../src/WtCore/WtDtMgr.cpp) 取线。缓存不足时，[WtDataReader](../src/WtDataStorage/WtDataReader.cpp) 读取已归档的 DSB 和盘中 DMB。默认不注册 Python Loader，缺少的分钟保留缺口。首次预热不足可随 Tick 重读本地数据。[取线规则与例子](specs/qmt-raw-bars-loader.md)

```mermaid
flowchart LR
    P["业务 Proxy"] --> T["策略 Parser"] -->|实时 Tick| S["CTA / HFT"]
    Q["全推 Proxy"] -->|订阅 Tick| F["QuoteFactory"] --> R["history/rt · 分钟 DMB"]
    Q -->|QueryBarsBatch| A["观衡采集服务"] --> H["history/his · 原价 K 线 DSB"]
    R --> D["WtDataReader"]
    H --> D
    D --> M["WtDtMgr"] -->|本地 K 线| S
    H -->|正式 CTA 回测| B["HisDataReplayer"]
    K["已有或单独准备的逐笔 DSB"] -->|正式 HFT 回测| B
```

同一笔市场行情经两路订阅分发。策略从业务 Proxy 收到 Tick 时，全推通道可能还在更新分钟线。观衡行情页又通过业务 Proxy 独立查历史。网页能看到某根 K 线，不能证明本地文件已覆盖它。先核对[行情目录和用途](specs/qmt-raw-bars-loader.md#实盘和回测共用的历史规则)，历史缺口在「系统管理 → 行情采集」补数。

### 全推 Tick 转换

配对和原地更新时，[生成器](../src/QmtAdapters/proxy/agent_codegen.py)读取 `common.proto`、`history.proto` 和 `market.proto` 的编译描述符，把仅依赖标准库的编码函数写入 QMT 模型。Agent 负责把 QMT 原字段映射为协议字段，转换时间、成交量和盘口单位。改动字段号后重新生成模型即可更新编码。新增数据项还要明确 QMT 来源、单位和缺失值语义。

单查和批查 K 线通过共享内存发送 `QBAR1` 二进制帧。固定证券和动态市场全推通过 `QTIK1` 帧发送只含 `ticks` 的 `TickBatch`。[全推 Proxy](../src/QmtAdapters/proxy/market.py) 解码一次，核验并按订阅过滤，再为每个订阅维护游标、重放和缺口通知。普通订阅和快照仍使用 `ParseDict`。对外 gRPC 接口、QuoteFactory 和 WT 内核保持不变。

直接构造依赖 [Agent](../src/QmtAdapters/agent/market.py) 输出的字段名和类型。时间和数量使用整数，价格和金额使用数值。未提供的盘口侧省略该字段，已知无挂单则保留空档位列表。Proxy 校验证券代码、时间戳和盘口结构，拒绝整数位置上的布尔值。转换失败时按 `DATA_LOSS` 处理，不发布半批行情。参见[全推回放结果](specs/qmt-performance-optimization.md#全推-tick-转换与回放)。

### 日内策略的停止与恢复

通用 CTA、HFT 与 QuoteFactory 共用管理器发布的行情目录、交易时段和日历。15:05 起观衡请求受管策略停止，逐个核实进程退出。默认 15:55 仍未排空时，采集器提前停止 QuoteFactory。正常情况下原生 Writer 于 16:00 开始收盘作业。采集服务默认 22:00 从 QMT 拉正式归档。下一交易日符合自动恢复条件的组合启动新进程，重新打开本地行情文件。[运行顺序](qmt-market-collection.md#收盘归档)

### 与原生 WT 的差异

WT 内核基于 `08b230dd`。项目通过 `src/QmtAdapters` 的行情与交易插件接入 QMT Proxy，构建入口也在该目录下。Writer、在线 Reader 和回测共用 `history` 根目录。原生 WT 在 `rt` 读写实时数据，在 `his` 读取正式历史。Writer 固定关闭历史转存。观衡负责进程排空和次日启动。[目录与使用边界](specs/qmt-raw-bars-loader.md)

### 回测与独立查询

正式沪深 CTA 回测使用本地原价 DSB 与交易日历。宿主对声明周期的行情检查时间顺序和回测区间内是否有数据，实际预热数量仍需策略判断。HFT 逐日检查 Tick DSB。回放、合成周期与历史缓存均使用原生 [HisDataReplayer](../src/WtBtCore/HisDataReplayer.cpp)。

托管回测使用原生回放器，本地缺行时不向 QMT 查询。独立研究脚本可使用原生自定义 Loader、CSV 和 `bAutoTrans`。该选项仅控制回放器的历史缓存，与 QuoteFactory 的 `disablehis` 相互独立。

独立回测脚本可为 `QmtHistoryLoader` 指定含预热期的固定 `[start, end)` 和固定 `as_of`，通过原生 `load_raw_his_bars` 请求整个区间。已有转存文件可能优先命中，见[注册示例](qmt-setup.md#独立回测显式加载-qmt-历史)。

研究脚本仍可用 [HistorySource.get_bars](../src/QmtAdapters/history/bars.py) 先查 WT，标签不完整时自行查 QMT。它不修改 WT 缓存。观衡行情页通过 `QueryBars` 读取历史，Agent 在同一命令内同步下载并读取。全推服务盘后独立走 `QueryBarsBatch` 发布正式归档。K 线协议需整套更新，SDK 校验版本后合并分段结果，详见[性能优化方案](specs/qmt-performance-optimization.md)。

## 账户、交易权限和重连

Proxy 按客户端证书识别连接，按账户绑定确定允许访问的资金账户。多个客户端订阅同一证券时，各自持有订阅号，Proxy 汇总它们的需求。一个客户端退订，仍有其他订阅者的证券会继续接收行情。[客户端登记与订阅恢复](../src/QmtAdapters/sdk/README.md)

Trader 首次登录时先读取资金、持仓、委托和成交。四项数据读齐，WT 才能建立账户初始状态。账户可查、通道就绪和允许下单是三个不同的判断。发送新委托还要满足策略部署的写入开关、当前客户端证书的 `writes_enabled` 写授权、Proxy 路由已确认提交（`route_committed`）以及五元组交易身份一致，Trader 也要核对未决命令并追平回报流。

交易请求超时后，Trader 按原命令标识查结果。跨交易日、交易回报断档，或者已发布的委托后来才确认归属时，Trader 使通道退出就绪状态。此时应启动新的 WT 进程，重新从柜台读取账户基线，避免在原持仓上重复累计。[Trader 实现](../src/QmtAdapters/trader/LiveTrader.cpp)

### 本地仿真券商与策略分账

策略分账支持本地仿真与 QMT 柜台。首次接管和次日恢复的持仓、委托、资金与费用核对见[分账设计](strategy-allocation-design.md)。

业务配对可在不重装 QMT Agent 的前提下运行时切换「本地仿真撮合（`local_paper`）」与「直连 QMT 柜台（`qmt_counter`）」两套物理隔离的 SQLite 账本（`trade_paper.sqlite3` / `trade_qmt.sqlite3`），策略侧沿用同一套交易与回报 RPC。本地仿真路由下，`PaperRouteChannelGuard` 物理阻断交易指令进入 QMT 终端，Proxy 的行情服务将未完成委托涉及的标的并入订阅集合，再把新 Tick 交给 `PaperBroker` 撮合。行情链路断开时，已受理的委托留在本地仿真账本，真实柜台没有接管路径。

委托受理、冻结、模拟成交、费用和该笔回报使用同一个交易日志事务。重启时从未完成委托恢复订阅，客户端按原游标续读回报。重置是本地仿真账本操作：停机后先归档 SQLite 快照并生成新的 `paper_ledger_generation`，再在一个事务中应用新参数、清理持仓、挂单、成交及回报游标；命令收据和去重记录按代际隔离。在本地仿真路由之上，单策略或多 CTA 组合还可启用[策略资金与持仓分账](strategy-allocation-design.md)，共用整数厘 `AccountLedger` 规则为每位成员独立核算资金、持仓批次与盈亏。操作步骤见[本地仿真券商](qmt-setup.md#本地仿真券商)。

## 观衡如何启动和接管服务

启动器守护 Guanheng Server，后者在同一个 FastAPI 应用中提供业务页面、管理接口和服务守护。本机 HTTP 与公网 HTTPS 各自建立会话并共用观衡账号，使用观衡用户名和密码登录后均可进入「系统管理」（详见 [远程访问说明](guanheng-remote-access.md)）。日常配置见 [`guanheng.json` 字段说明](../apps/guanheng_manager/README.md)。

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

在线策略页通过当前实例的 WtMonSvr 请求启动或停止指定组合。组合编号必须与页面显示及服务端绑定一致；启停使用 WatchDog 已登记的进程配置。仿真和实盘账户仍由 QMT 与 Proxy 配对决定，启动操作不会更改配对。已有只读监控配置可继续使用。控制请求需通过观衡会话、同源与操作权限校验，超时后重新读取状态。
