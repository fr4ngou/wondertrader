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

Python 使用[工程版 wtpy](wt-native-build.md)，封装来自固定版本，WT 内核与 QMT 组件由同一份源码构建。在线入口用 `WtEngine` 和 `WtPorter`，回测入口用 `WtBtEngine` 和 `WtBtPorter`。对接 QMT 需要构建的三个动态库是 `ParserQmtProxy`、`TraderQmtProxy` 和 `QmtProxySdk`。历史加载器是一个 Python 对象，在启动引擎时注册。Windows 使用 DLL，Linux 使用 SO，两端使用相同的 Proxy 协议。[插件构建定义](../src/QmtAdapters/CMakeLists.txt) · [协议](../proto/qmt/proxy/v1/)

| | 在线运行（实盘或仿真） | 历史回测 |
|---|---|---|
| 行情从哪里来 | Parser 把 QMT 推送的 Tick 交给 WT；CTA 首次取线和扩窗优先用 QMT 返回的已闭合原价线，缺项回退本地 `.dmb` / `.dsb` | 回放器按历史时间推进，读取本地发布的 DSB 或示例配置的样本数据 |
| 策略如何交易 | 原生模式由 CTA 执行器或 HFT 经 Trader 交易；本地仿真分账模式由 Python 分账协调器经 SDK 合单交易 | 同一策略使用相应的 CTA 或 HFT 回测引擎，资金、持仓和成交由 WT 模拟 |
| 需要哪些 QMT 组件 | 按模式配置 Parser、Trader / Python SDK 与本地行情目录；仿真或实盘取决于业务 Proxy 当前生效的交易路由 | 读取本地 DSB 或随包样本离线运行；自定义研究策略按需注册 Python 加载器直查 Proxy |

[策略示例](../strategies/wtpy_demos/README.md)里的 CTA 和 HFT 分别共用一份在线与回测策略代码。在线实时行情、交易经过业务 QMT Proxy，CTA 在线首次取线优先查询业务 Proxy，正式 CTA 回测优先读本地归档，配置 QMT 客户端后可按缺口补数。HFT 在线按股票或 ETF 的交易单位和可卖数量运行，离线回测使用 IF 股指期货逐笔样本。

## 历史 K 线从哪里读

### 在线 CTA 首次取线

受管 CTA 示例和八 ETF 通过 `WtEngine.set_extended_data_loader(loader)` 注册 [QmtHistoryLoader](../src/QmtAdapters/history/wtpy_loader.py)。[工程版 wtpy](../scripts/project_support/wtpy_range.py) 把回调交给 [WtPorter](../src/WtPorter/WtPorter.h)，由 WtRtRunner 实现 [IHisDataLoader](../src/Includes/IDataReader.h)。WtDtMgr 在初始化 [Reader](../src/WtDataStorage/WtDataReader.cpp) 时传入这个对象。当 Loader 实现了 `load_bars_by_range`，Reader 自动对沪深 m1、m5、d1 使用[区间读取](../src/WtDataStorage/WtRangeReader.cpp)。只有传统回调或没有注册 Loader 时沿用 WT 原有读取流程。

沿用 `wt_local` 的本地盘中、归档和日历配置。启动时核对交易日历版本、覆盖和沪深休市日，并通过 `basefiles.holiday` 加载 CHINA 假日表。Reader 通过品种的交易时段和 WT 原生 `isHoliday` 判断可用标签，跳过周末及登记的休市日。WT 假日表只记录休市日，无法说明日历覆盖到了哪一天。受管 CTA 示例会在启动时校验预热日期区间，主周期预热和策略计算都核对所需根数与时间标签。主机须使用北京时间。

```mermaid
flowchart TD
    A["策略 stra_get_bars 或 stra_prepare_bars"] --> B["WtPorter → WtDtMgr"]
    B -->|首次建立或缓存根数不够| C["WtDataReader 计算交易标签"]
    C --> L["IHisDataLoader.loadBarsByRange → WtRtRunner"]
    L --> D["wtpy → QmtHistoryLoader.load_bars_by_range"]
    D --> E["HistorySource.query → 业务 Proxy QueryBars"]
    E -->|原价、完整分页| F["Reader 按闭合标签合并"]
    H["当天分钟线 .dmb"] -->|仅补同标签| F
    I["以前交易日 .dsb"] -->|仅补同标签| F
    F -->|齐全| G["按后缀复权一次，交给 WT 缓存"]
    F -->|仍缺线| J["记录首个缺口，跳过本轮"]
    B -->|已缓存| K["返回缓存窗口，盘中按 .dmb 增量更新"]
```

1. Reader 取策略截止时间与主机当前时间的较早者，按 WT 交易日历和交易时段倒推最近 N 个闭合标签。盘中 Tick 回调里的策略时钟可能指向下一分钟，受管 CTA 示例按相同规则核对已闭合的线。沪深 `m1` 从 09:31 开始，`m5` 从 09:35 开始，跳过午休和休市日。`d1` 在 15:00 后可见，标签为交易日零点。
2. 按交易周期前后各扩一根，右侧只预取已经闭合的线。例如 10:40 取 100 根 `m1`，目标为上一交易日 14:31 至 15:00 及今天 09:31 至 10:40。查询从上一交易日 14:30 开始。如果实际已到 10:41，可以一并预取 10:41，本次最多返回到 10:40。
3. WtPorter 回调传入首尾两个包含在内的北京时间标签。wtpy 将末标签加 1 毫秒，调用 `load_bars_by_range(stdCode, period, start, end, feeder)`。若预取越过行情日历边界，QmtHistoryLoader 按交易所裁剪发往 QMT 的请求，Reader 仍核对全部 N 个目标标签。例如日历从周一开始且第一根所需日线是周一，额外预取的上周五会被裁掉。Loader 查询范围内的原价，固定 `adjustment='none'`，读完同一版本的所有分页后回传实际行。`feeder` 只在本次回调线程内同步使用，Reader 收到后复制数据。无需再次查询交易日历。
4. 同一标签优先用有效 QMT 行。QMT 返回稀疏结果、空结果或请求失败时，今天的分钟线从 `work/market/rt` 补，以前交易日从 `history/his` 补。多查的旧线不能代替缺失标签。合并只在进程内进行，不修改文件和盘后归档。仍有缺口时不把短窗口交给强制缓存的 WtDtMgr。受管分钟示例在后续收到 Tick 时按分钟重试主周期预热。
5. 同一证券和基础周期共用原价。普通代码返回原价，`-` 按 Reader 当前加载的累计因子做等比前复权，`+` 做等比后复权，只调整开高低收。缺因子时拒绝复权请求。具体部署和验收见[历史加载器](qmt-setup.md#注册-cta-历史加载器)。

首次成功后，WT 内核的 WtDtMgr 缓存结果，Reader 按闭合时间追加后续分钟线，跳过已经交付的标签。窗口向前扩展且超出缓存时可再次查整段。策略仍检查时间标签和完整性。本次只处理首次取线和扩窗，首读之后新发生的断流不会自动逐根回查。通用 CTA 可以通过交易日切换刷新历史缓存。仍沿用旧生命周期的策略按交易日重启。

### 通用 CTA 跨交易日运行

观衡托管的通用沪深白盘 CTA、HFT Demo、八 ETF 和 QuoteFactory 使用同一份 `dist/common/sessions.json` 及已发布的交易日历。WT 按 `SD0930` 判断实盘时段。策略在启动时加载日历快照，重新发布或修订交易日历后需要重启策略以加载新版本。启用 `env.product.rollover` 的 CTA 和 HFT 使用同一个白盘时钟及 Reader 生命周期。HFT 的账户通道跨日规则由其交易插件另行处理。

- 白盘时钟和 Tick 推进分钟，收盘时给 Writer 短暂的时间写出最后一根线。到期仍缺线则记录警告。已写出的最后一根线先分发，再通知策略收盘，并解除盘中 `.dmb` 映射。盘后仍可查询历史，Reader 保持实时文件关闭。若直接收到次日 Tick 才发现上日未收盘，则补做上日关闭和文件释放，跳过已经过时的策略调度。
- 下个交易日开盘时，仍在运行的引擎重置分钟位置和当天的读取状态，保留策略实例、订阅及持仓。Reader 按当天日期检查新 `.dmb`，避免误读旧文件。WtDtMgr 和 Reader 清除既有历史窗口与派生周期缓存，重新取线时优先使用盘后发布的正式 DSB，再按需从 QMT 补齐。
- QuoteFactory 每天仍在盘前加载新证券清单。它按原生 `proctime` 处理缓存，观衡检查收盘标记、快照及清理结果后让其退出。正式归档按 `archive_time` 另行调度。

八 ETF 通过 wtpy 的 `load_adj_factors` 回调向在线 Reader 提供经核验的因子，开盘时丢弃上一个交易日的 Tick 快照和日线分析结果。模型求值前核对当日已发布的因子。启用白盘 `rollover` 的在线 CTA 和 HFT 都可以在串行行情回调中调用 `stra_reload_adjustment_factors()`。Reader 从 Loader 重新读取因子，成功后使复权缓存失效，策略再次取线即可使用新因子。通用 HFT Demo 使用原价盘口，使用复权线的策略需自行提供 `load_adj_factors`。实盘柜台的账户基线保护继续生效，CTA 的行情和策略进程可继续运行，恢复写入仍须使用重新核对资金、持仓、委托和成交的新会话。

### 回测与独立查询

正式沪深 CTA 回测通过 `WtBtEngine.set_extended_data_loader(loader)` 注册区间 Loader。八 ETF 也使用这条路径。工程版 wtpy 根据 `load_bars_by_range` 的实现选择注册方式。实盘与回测共用 QmtHistoryLoader、交易时段和基础周期的标签规则。

1. HisDataReplayer 根据策略请求的根数和回放时钟倒推预热起点，将此后的行情准备到回测结束。八 ETF 按策略需要请求其原有的预热交易日数。Loader 的构造函数无需传入固定回测窗口。
2. 先读本地原价 DSB。使用原生 `mode: csv` 时先尝试同路径的 DSB 缓存，再读 CSV。自行准备的 CSV 需要与补数源使用相同的原价口径和闭合标签。
3. 按交易日历和时段核对时间标签。仅向 Loader 请求缺口及相邻标签。同一标签保留有效的本地归档，QMT 返回的原价补充缺失行。整日无行情只有收到 QMT 明确停牌结果才可跳过，预热因此不够时继续向前找。其他未解决的缺口使本次回测失败。
4. 合并结果只存在于当前回测进程。WT 应用已配置的复权因子和分钟周期合成，回放游标限制策略只能看到已闭合数据。扩窗保留下一根待回放线的位置。

区间补数面向沪深 m1、m5、d1 和用 m1、m5 合成的分钟周期。其他市场、多个交易日合成的周期及 HFT 逐笔数据继续沿用 WT 原生流程。传统 Loader 的 `bAutoTrans`、未注册 Loader 的读取顺序，以及原生 CSV 回测的转储行为继续有效。带区间 Loader 的读取路径不写 DSB，且与 `bAutoTrans` 的取值无关。

研究脚本仍可用 [HistorySource.get_bars](../src/QmtAdapters/history/bars.py) 先查 WT，标签不完整时自行查 QMT。它不修改 WT 缓存。观衡行情页及在线 Loader 都通过 `QueryBars` 读取历史，Agent 在同一命令内同步下载并读取。全推服务盘后仍独立走 `QueryBarsBatch` 发布正式归档。

## 账户、交易权限和重连

Proxy 按客户端证书识别连接，按账户绑定确定允许访问的资金账户。多个客户端订阅同一证券时，各自持有订阅号，Proxy 汇总它们的需求。一个客户端退订，仍有其他订阅者的证券会继续接收行情。[客户端登记与订阅恢复](../src/QmtAdapters/sdk/README.md)

Trader 首次登录时先读取资金、持仓、委托和成交。四项数据读齐，WT 才能建立账户初始状态。账户可查、通道就绪和允许下单是三个不同的判断。发送新委托还要满足策略部署的写入开关、当前客户端证书的 `writes_enabled` 写授权、Proxy 路由已确认提交（`route_committed`）以及五元组交易身份一致，Trader 也要核对未决命令并追平回报流。

交易请求超时后，Trader 按原命令标识查结果。跨交易日、交易回报断档，或者已发布的委托后来才确认归属时，Trader 使通道退出就绪状态。此时应启动新的 WT 进程，重新从柜台读取账户基线，避免在原持仓上重复累计。[Trader 实现](../src/QmtAdapters/trader/LiveTrader.cpp)

### 本地仿真券商与策略分账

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

在线策略页通过当前实例的 WtMonSvr 请求启动或停止指定组合。组合编号必须与页面显示及服务端绑定一致；启停使用 WatchDog 已登记的进程配置。仿真和实盘账户仍由 QMT 与 Proxy 配对决定，启动操作不会更改配对。已有只读监控配置可继续使用。控制请求只接受本机同源页面，超时后重新读取状态。
