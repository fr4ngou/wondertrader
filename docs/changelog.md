# 架构演进与修改历史

本文记录观衡与 WonderTrader 量化交易系统的关键架构设计与功能演进里程碑，便于追溯设计决策、模块职责与协议边界。

---

## 2026-12-22 · 恢复原生 WT，统一行情目录

- `1b5eafda` 将 WT 内核恢复到 `08b230dd`。QMT 插件与工程构建入口集中在 `src/QmtAdapters`。工程版 wtpy 配套 ABI 12。在线 CTA、HFT 使用各自的原生时钟和本地 Reader。
- `3f7f222c` 统一 Writer、在线 Reader 与正式回测的 WT 根目录。QuoteFactory 在 `history/rt` 生成盘中分钟线。观衡采集服务从 QMT 发布 `history/his` 下的正式 K 线。管理页移除 Tick 归档开关，保留已存在的逐笔文件。
- 运行配置、迁移和排查以[采集与归档](qmt-market-collection.md)、[行情读取规则](specs/qmt-raw-bars-loader.md)为准。下方各条记录对应当时的版本。

## 2026-12-22 · 合并实盘分账和次日恢复

- 保留实盘逐笔费用、手动信号与自动 CTA 混合编组、四层账户视图及 CLI 状态。首次在观衡启动实盘分账必须确认柜台目标。正常收盘退出后，次日沿用成员本金与原账本，重新核对部署、账户、持仓和挂单，不重复接管初始持仓。见[分账设计](strategy-allocation-design.md)。
- 历史查询调用方超时后，已派发请求在共享内存传输时限内仍可接收并消费迟到回包，避免影响后续请求。交易日历保留默认日历覆盖检查，日期倒序返回 `INVALID_ARGUMENT`，范围超出覆盖返回 `FAILED_PRECONDITION`。
- 本地验证使用模拟柜台和重新编译的 Linux x86-64 WT，覆盖实盘路由分账、持仓差异、停机回执、节假日后自动恢复、CTA/HFT、回测和 DSB 归档。未连接真实券商账户。

## 2026-12-22 · 在线策略恢复日内运行

- 移除在线当天补线、宽限期、常驻跨日时钟与因子热重载。CTA、HFT 直接用本地 DSB 和 DMB，保留原生历史回调。升级到 ABI 11 需[成套重建](wt-native-build.md)。
- [采集与策略](qmt-market-collection.md)共用 `history`。先排空并停止策略，Writer 再清实时缓存。默认 22:00 按全推 QMT 数据发布正式 K 线。下一交易日自动恢复符合条件的只读、本地仿真和实盘组合。实盘须正常排空退出，再次通过原有账户与持仓核验，异常退出不自动拉起。
- 修复开盘首笔 Tick 提前暴露未闭合行和集合竞价触发首分钟的问题。HFT 在闭合上一分钟后先更新引擎时间，再派发新 Tick。回测保留 DSB、CSV、原生 Loader 和转存能力。以下早期记录中的当天补线与进程内跨日方案已被本次改动替代。

## 2026-12-22 · 移除八 ETF 策略接入

- 删除八 ETF 共振的策略、启动与回测入口和专用复权验收。
- 通用 CTA、HFT 与仿真分账继续使用现有入口。[在线示例配置](../strategies/wtpy_demos/common/online.example.json) 移至公共目录。

## 2026-12-22 · 精简 WT 实盘取线和回测分发

- CTA 和 HFT 共用原生历史缓存。当日首次缺线时直接尝试可选的 `loadTodayBars`。未注册或返回 `false` 时使用本地数据，只缓存首次实际补到的缺口。收盘解除文件映射后，已有订阅仍可用当日原价行扩窗。换日重置游标、旧报价和复权缓存。
- 修正沪深股票和 ETF 复权、分批历史回调、跨线程切片寿命及 CTA 线程池退出顺序。分钟更新只匹配相关订阅。用 RapidJSON 成员迭代器避开 Windows 的 `GetObject` 宏，移除未使用的 QMT 模拟后端，见[兼容说明](wt-native-build.md#版本与兼容性)。
- 实盘与回测统一沪深 DSB 时间校验、分批历史和复权处理。重复或倒序的有效归档行会触发错误，失败回调已交付的数据不会混进后续来源。传统历史转存与首次加载采用同一顺序检查。
- 合并五类 DMB 映射和切片复制逻辑。每次按已校验的记录数取片，保留旧文件头兼容和跨日释放。CTA、HFT、SEL 通过引擎推进分钟，策略回调在数据锁释放后分发。
- 回测保留原生 `bAutoTrans`。模拟 Tick 和闭合分发不再频繁复制全部序列，处理回调新增订阅和主辅日线日期不齐。
- 外部接入的交易接口可在未传 WT 配置时完成连接。连接返回前收到就绪回调也不会被覆盖。QMT 异步拒单使用独立委托副本，避免回调引用已退出线程的对象池。
- 修复历史根数被未收盘日线或无效复权行占用、同日补档不能重读、沪深旧前复权文件基准失效的问题。非沪深股票未提供因子时保留原价。未跨日模式兼容旧日期头内的今日分钟行，只有旧行时释放映射。
- 单线程 CTA 也持有独立切片。修复回测中辅助周期缺口的可见性、预热后动态订阅的重复通知、主周期闭合回调内取线漏调度和损坏 DSB 污染后续运行的问题。旧版验证记录见 `ce8222bf` 中的 `docs/specs/qmt-raw-bars-loader.md`。
- 修复未闭合尾根占用扩窗根数、复权因子重载丢失周期前半段、迟到 DMB 漏推及 SEL 历史快照干扰实时订阅的问题。收盘重新检查 DMB 映射，过滤日期为零的日线。
- CTA、HFT 在时钟初始化后才接收行情。停机先排空在途调用和交易回调，再释放策略上下文。跨线程保留的订单可以在创建线程退出后释放。
- SEL 退出时关闭新行情入口并等待在途回调，定时任务按策略上下文分发且同一时刻仅执行一次。修复后台任务线程回收和部分行情插件退出时的等待问题。
- 删除 C++ Loader 的能力查询虚函数后，原生接口布局变化，运行包版本升至 `wtpy_abi_revision=10`。请[一起重建原生库和工程版 wtpy](wt-native-build.md)，Python 回调签名和回测转存规则不变。

## 2026-12-21 · 实盘只补当天，回测读取本地 DSB

- [在线 CTA 和 HFT](system-design.md#cta-与-hft-在线取线) 用可选的 `load_today_bars` 替换区间回调，保留原生两个历史接口。每个交易日、原价证券、基础周期只在首次含当天的窗口中检查一次。Reader 先复用原价缓存和当天分钟 DMB，发现缺口时由 Loader 一次查询当天已闭合原价。仅在内存中补缺，历史不足时按本地 DSB 实际根数返回。
- [分钟线宽限期](qmt-setup.md#在线取线与原生库升级) 默认 10 秒。已有数据直接使用，只缺宽限期内的尾线时立即使用前一根结束的窗口。宽限期结束、扩窗、切换复权或首次查询失败均不触发再次补线。次日重置首次检查状态。
- [正式 CTA 回测](system-design.md#回测与独立查询) 不再注册 QMT Loader，移除回测区间回调、停牌判断和补数配置。保留原生 CSV、传统加载器与转存。稀疏回放按已闭合的实际行推进，不为只有预热的窗口生成结算。
- 移除沪深回测专用读盘分支，统一使用 WT 的 `HisDataReplayer`。修复首次取线、模拟 Tick 的可见边界、多日线提前暴露收盘价、复权基准和辅助行情重复回调问题。传统 Loader 成功返回空结果时不写空文件。回归用例见[原生回测验证](../tests/integration/qmt_cpp_adapters/wtpy_bt_range_history.py)。
- 独立回测脚本可显式传入含预热期的固定区间和截止时刻，复用 `QmtHistoryLoader.load_raw_his_bars`。原生 `bAutoTrans` 保持默认值及转存行为，回测不调用当天回调。
- 修复 CTA 读到只有未闭合首根的合成周期时访问空切片的问题。跨日保留订阅的第一根照常通知，盘中新订阅不会把先前的分钟快照重放为信号。
- 工程版 wtpy ABI 升为 9，在线扩展注册入口改为 `register_ext_data_loader_v3`。需同步重建并安装原生库和 wheel，复权凭证按新 Reader 与 Porter 重新核验。
- 全推 Proxy 批量构造 Tick Protobuf，普通行情订阅与快照保持原转换路径。单独应用这项优化只需更新全推 Proxy，无需重新配对。若同时升级上面的 Loader，仍须重建原生运行包和配套 wtpy。

## 2026-12-21 · QMT 历史查询和区间补数

- `QueryBars` 和 `QueryBarsBatch` 原地升级。Agent 过滤沪深股票和 ETF 的 09:30 分钟占位线，直接编码 Protobuf。Proxy 透传结果，SDK 在容量超限时拆分并沿用首次生效的截止时间。
- 全推 Proxy 移除历史查询专用互斥。K 线独立发帧，符合条件的停牌和复权查询可合帧。手工补数预取下一批缺失数据，主线程按序发布正式历史文件。
- 本次变更需要一起更新 SDK、协议桩、Proxy 和配对脚本。升级及本地验证见[性能优化方案](specs/qmt-performance-optimization.md)。

## 2026-12-18 · 通用 CTA 与八 ETF 跨交易日

- 通用 CTA 与 QuoteFactory 复用 WT 时段模板及观衡发布的交易日历。QuoteFactory 按原生 `proctime` 处理盘后缓存，观衡继续按完成状态每日停启 Writer。正式归档继续按 `archive_time` 调度。
- 通用 CTA 进程收盘时释放 `.dmb` 映射，次日重置读取位置并刷新历史，保留订阅和持仓。原生运行包版本标识更新为 `wtpy_abi_revision=6`。
- 八 ETF 实盘接入同一套 CTA 跨日流程，使用 wtpy 的复权因子回调更新经核验的因子。八 ETF 回测共用交易时段和日历，继续通过 WT 回放原价归档、等比前复权及账户成交。
- CTA 保留不同标的的同日有效乱序 Tick，休市日启动后在首个交易日刷新缓存和因子。午休和收盘由交易时钟更新交易状态。传统 Reader 在实时后复权因子可用后提供分钟线，空 Tick 查询返回无数据。组合持仓更新和浮动盈亏汇总使用同一把锁。
- 跨日预热失败后，策略取线仍会校验历史窗口。CTA 按标的拒收早于该标的最新行情的 Tick，收盘按主周期是否收到最后一根线调度。八 ETF 在当日因子发布后可在线核验并刷新复权缓存。

## 2026-12-18 · 回测区间 Loader

- 正式沪深 CTA 与八 ETF 回测接入 `load_bars_by_range`。先校验本地归档，按预热与回放范围补缺口。确认停牌可跳过，其他缺口使任务失败。回放按闭合可见时间读取。
- 移除项目的固定窗口 Loader，保留 WT 传统 Loader、`bAutoTrans` 和原生 CSV 模式。区间补数只在内存合并。升级需重建原生库与工程版 wtpy，运行包版本标识为 `wtpy_abi_revision=4`。

## 2026-12-18 · 在线 Reader 自动选择区间加载

- 移除 `range_loader`、`calendar_first`、`calendar_last`。Reader 根据 Loader 的区间能力自动选择取线流程，直接用 WT 交易时段和休市日计算窗口。保留传统固定窗口、本地读取和回测路径。
- QMT 预取按交易所日历裁剪，受管 CTA 示例预热与策略计算共用闭合时间和覆盖校验。升级请[重建原生库和工程版 wtpy](qmt-setup.md#在线取线与原生库升级)，运行包版本标识更新为 `wtpy_abi_revision=3`。

## 2026-12-18 · 在线区间 Loader 接入 WtPorter

- [在线取线](system-design.md#cta-与-hft-在线取线) 使用 `WtEngine.set_extended_data_loader`，通过 WtPorter、WtRtRunner 和 IHisDataLoader 向 Reader 提供区间数据。删除 WtDataStorage 的独立注册导出和全局回调。
- 保留固定窗口加载接口及八 ETF 离线回测。区间注册与配置提交互斥，配置提交后禁止切换区间 Loader。升级需[重建工程版 wtpy 与原生库](qmt-setup.md#在线取线与原生库升级)，八 ETF 重新核对 510300 复权。

## 2026-12-18 · WT 原生库与 Python 封装统一构建

- [原生构建入口](wt-native-build.md) 默认编译全量组件，可选择观衡核心版。源码、依赖清单和验证工具入库，生成的动态库、程序和 Wheel 保留在 build 下。
- 观衡在线策略、回测、监控和采集使用同一批原生库。打包时适配固定封装，构建时检查导出、结构体与文件摘要，运行时核对版本。更新失败时恢复旧包。
- 迁移到 `build/wt-native/runtime`，在线 Reader 取消运行时复制。首次升级先停止相关进程，执行 setup、build 和 check，八 ETF 重新核验复权凭证。

## 2026-12-18 · 在线 CTA 首次取线

- 受管 CTA 使用[区间 Reader](system-design.md#cta-与-hft-在线取线)按交易时段计算窗口，优先取业务 QMT 原价，同标签回退到当天 DMB 和历史 DSB。完整后统一复权，失败不缓存残缺窗口。
- 八 ETF 在线和离线回测共用 `QmtHistoryLoader`。升级需[重建运行包](qmt-setup.md#在线取线与原生库升级)并为八 ETF 在线重新完成 [510300 对账](qmt-market-collection.md#复权因子同步)。盘后归档保持独立。

## 2026-12-18 · 采集恢复与持续守护

- 核对观衡与全推 Proxy 的交易日历后，按上个交易日的清单和进度补齐正式归档及复权因子。QuoteFactory 在交易日 09:00 至 15:00 满足条件就优先启动。异常退出遗留的旧分钟缓存移到采集工作区供排查。[采集服务启动与恢复](qmt-market-collection.md#采集服务启动与恢复)
- 单日归档在轮内保存已尝试的失败项。区间补数遇到全推历史锁忙时续跑同一批。调度预算结束后保留已收到的 K 线，把尚未发出的单查回退和停牌核验留到下一轮。[批量查询与断点](qmt-market-collection.md#批量查询与断点)
- 观衡 Guardian 持续退避重试，等待时间最多 5 分钟。失败次数和剩余等待时间可在守护进程重启后恢复。[停止与排查](../apps/guanheng_manager/README.md#停止与排查)

## 2026-12-18 · QuoteFactory 只保留盘中分钟线

- 关闭 Tick 归档时，QuoteFactory 使用原版 `disablehis` 停写原生历史 `.dsb`，盘中仍写入 `.dmb`，收盘后保留原生清理和收盘标记。观衡继续通过 QMT 发布正式 K 线。[采集和归档](qmt-market-collection.md#收盘归档)
- QuoteFactory 收盘处理和 QMT 正式归档改为独立配置，分别默认 `16:00` 和 `22:00`。观衡确认收盘作业清理完毕后停止 QuoteFactory 子进程，采集服务继续调度正式归档。已有部署沿用已保存的正式归档时间。[采集和归档](qmt-market-collection.md#收盘归档)
- 以前交易日的手工单日重试和区间补数可在盘中执行，按批为当天自动归档让出调度。全推 Proxy 的原价 K 线单查和批查移除时段限制，继续串行查询。[手工补数与每日归档](qmt-market-collection.md#指定区间补数与每日归档)

## 2026-12-17 · 正式 K 线统一来自 QMT 历史

- 每日归档按已固化的当天证券清单，通过全推 Proxy 查询 QMT 原价日线、1 分钟线和 5 分钟线。QuoteFactory 合成线供盘中策略读取，旧版未完成的混合归档按 QMT 重新核验。
- 单日归档和区间补数会记录 QMT 返回空而正式文件仍有当天旧记录的差异，保留原文件并撤销该日已有的核验证据。已发布的历史可按指定日期手工复核。[归档与补跑](qmt-market-collection.md#归档结果与补跑)

## 2026-12-17 · 休市日全天开放历史归档

- 观衡的归档调度和全推 Proxy 的 K 线查询使用已登记的交易日历识别工作日休市。休市期间，单日补跑和手工区间补数都能在白天执行。工作日缺少日历覆盖时沿用交易日的时间保护。已有配对可直接用于本次观衡与 Proxy 更新。[归档说明](qmt-market-collection.md#归档结果与补跑)

---

## 2026-12-17 · QMT K 线分页、停牌查询和归档回执

- 单查与批查首次请求都由 Agent 在同一条共享内存命令中同步下载并读取 K 线。Proxy 统一用版本与续页令牌冻结结果，批查按每页总根数分页。开盘时的 09:30 记录仍由 Proxy 过滤。
- 历史下载随行情查询执行。管理器、配对配置和证书签发均去掉独立的下载授权。
- 停牌查询按单证券和日期范围读 QMT 日线填充后的标记。Proxy 返回 QMT 实际给出的日期，采集端按需要使用交易日历。
- 归档按实际 K 线写入 DSB，并分别统计已归档、停牌、无数据和待补。成功返回空行情的项目不触发重试，查询或写入失败的项目保留待补。
- 升级需要同步构建 Proxy、配对 SDK、Agent 和观衡采集端。已有配对可原地刷新并重新安装 Agent。[SDK 接口](../src/QmtAdapters/sdk/README.md) · [归档与部署](qmt-market-collection.md)
- 国金 QMT 验收覆盖业务和全推两条通道。用 12 月 16 日的 `510300.SH`、`159780.SZ` 比较单查与 6 页批查，每只均返回 240 根 1 分钟 K 线，09:30 标签已过滤。10 月 1 日的日线批查成功返回空结果，停牌查询返回节前节后的实际日期。两只证券的 1 分、5 分、日线共 6 项在独立目录写入 DSB 并回读通过，随后恢复观衡采集调度。

---

## 2026-12-15 · 全市场动态采集、列式历史协议、配对原地刷新与本地仿真分账

- **QMT 历史协议与批量查询**：新增多标的 `QueryBarsBatch`，Agent → Proxy 共享内存回包统一改为 `columns + bars` 列式结构，对外 `Bar.time` 统一收敛为单个 Unix 秒时间戳，`09:30` 连续竞价过滤收口至 Proxy；正式 CTA 策略（八 ETF 与示例）统一收敛至 `wt_local` 本地行情与盘前 `QueryAdjustmentFactors` 复权因子链路。[SDK 说明](../src/QmtAdapters/sdk/README.md) · [全推采集与盘后归档](qmt-market-collection.md)
- **按市场动态全推、重试上限与手工区间补数**：全推 `SetSubscription` 支持 `markets=["SH", "SZ"]`，`ParserQmtProxy` 自动跳过盘中新出现而未入静态合约表的证券；按日归档自动补跑限制为最多 3 次（间隔 1 小时）并在管理台展示历史回执；新增手工跨日「区间补数」（[archive_range.py](../apps/guanheng_manager/guanheng_manager/archive_range.py)）与 `history/.coverage` DSB 摘要核验免重查机制。
- **配对原地无感更新**：QMT Proxy 管理器新增「原地更新配对」（[install.py](../src/QmtAdapters/manager/install.py) `refresh_pair`），在停机排他锁下备份旧产物（自动保留最近 3 份有效备份）、更新 `strategy.py` 与 `sdk/` 协议桩并重签 `pair.json`，保留既有证书、权限、路由和账本。
- **WT 组合管理、回测回放与本地仿真策略分账**：观衡接入 WT 组合管理、受管调度、委托成交监控以及回测实时回放进度与归档整理；抽离公共整数厘账本 [account_ledger.py](../src/QmtAdapters/account_ledger.py)，落地本地仿真首版策略资金与持仓分账（[account_allocation.py](../strategies/account_allocation.py)、[paper_allocation.py](../strategies/paper_allocation.py)），支持首次存量持仓接管、异常只减仓、30 秒挂单超时自动撤单与未结委托跨重启恢复。[策略资金与持仓分账设计](strategy-allocation-design.md)

---

## 2026-12-14 · 观衡启动器与 Guanheng Server 分工

- Windows 观衡启动器改用 Win32 小窗口，取消本机 18125 监听。Web 和系统管理仍共用 Server 的端口。
- [`5147c45c`](https://github.com/fr4ngou/wondertrader/commit/5147c45c) 将桌面入口收窄到 Server 的启停和守护。基础服务通过「观衡 Web → 系统管理」操作。单独重启 Server 时，原有监控、市场观察和行情采集进程继续运行。
- 服务端设置集中在 `build/guanheng-manager/guanheng.json`。业务连接、全推连接和策略连接按用途登记，私钥与登录材料单独保存。账户和行情共用业务只读连接，无需常驻账户采集器。
- [操作手册](../apps/guanheng_manager/README.md)和[联合交付记录](guanheng-joint-delivery.md)说明当前部署与验收步骤。以下记录保留当时的实现。

## 2026-12-13 · Windows 全新部署与观衡自动接入

- `scripts\init.cmd` 一次准备 Python 3.12 环境、运行目录和原生插件，并生成全推所需的合约清单。管理器在新建采集实例时预填合约表和 WtDtHelper 路径。在使用 pip 镜像的机器上，Proxy 构建优先尝试该镜像，失败后回退到 PyPI，下载仍按锁文件校验。[部署与验证](qmt-setup.md)
- 启动观衡时会自动使用唯一业务实例的内置只读客户端。行情按需查询，Proxy 本地仿真账户由独立采集器定时更新。缺少版本号的回测记录仍可打开报告，策略页显示「仅有回测记录」。
- 无影从空 `build` 目录重建，补上镜像支持后分步跑完安装和构建。业务、全推两个 Agent 均通过共享内存握手。观衡读到了沪深 300 日线、比亚迪 1 分和 5 分 K 线、本地仿真资金及持仓、委托和成交列表。CTA、HFT 样本回测和插件 mock 通过。此次真实 QMT 验收覆盖只读查询和握手，盘中全推落盘与盘后归档待交易日验证。

---

## 2026-12-12 · QMT Proxy 多实例管理器重构与双账本运行时路由架构

### 一、背景与解决的旧版痛点

在多券商/多账户与全市场采集并行的实际运行场景下，旧版基于 Tkinter 的单实例 QMT Proxy 管理器存在以下结构性问题：

1. **单实例耦合与「全推采集」强行拼接**：旧版只纳管单一 `default_instance`，后续以侧边栏页签形式叠加「全推采集」，实际采集是独立配对与独立 Proxy 进程，在界面中被混为一体，也无法同时管理国金实盘/国金仿真两套软件目录或多个业务实例。
2. **「本地仿真」与「QMT 柜台」绑定在 Agent 脚本内**：旧版通过能力编辑向导生成含或不含 `paper_broker` 的配对，切换仿真与实盘不仅需要重建配对，还需重新安装 QMT Agent 脚本，流程繁琐。
3. **冗余的双层交易写入控制**：管理器端提供全局「交易写入」总开关，与策略配置（`online.local.json`）中的 `enable_execution` 职责重叠。
4. **采集路径拆分与归档时间硬编码**：盘中工作区（`work`）与正式归档目录（`history`）由用户手动分填两个绝对路径，容易配错与 WT 内核的读取路径；盘后 DSB 归档时间硬编码为 `16:00`；页面同时重复出现启停 Proxy 按钮；待补归档缺少失败标的展开查看与一键重跑入口。
5. **客户端凭据管理缺乏辨识度**：mTLS 客户端仅以 UUID 展示，缺少业务别名；缺乏针对 WT 在线策略、观衡与只读账户采集器的开箱即用配置片段生成。

---

### 二、核心架构与交互变更

#### 新旧架构对比

| 维度 | 旧版实现 | 本次重构后版本 |
|---|---|---|
| **交互载体与皮肤** | 单实例 Tkinter 桌面窗口（依赖 Tcl/Tk） | 本机 `127.0.0.1` 环回 HTTP 服务 + Edge `--app` / 浏览器 + Win32 `Shell_NotifyIconW` 系统托盘；支持 **浅色 / 暗黑 / 跟随系统** 三档离线皮肤（零新增第三方 wheel、零外部 CDN） |
| **实例模型** | 单一 `default_instance` 叠加「全推采集」页签 | 统一多实例清单（`business` 业务主通道 / `collection` 全推采集网关），每个实例独立绑定 QMT 目录、模型名、配对目录与监听端口；新增「随管理器启动」与「崩溃自动拉起守护（Guardian）」 |
| **旧版迁移** | 仅读取旧全局或本机单实例登记 | 启动时 `migrate_legacy()` 自动将既有 `default_instance` 与 `collection/collection.json` 无损迁入多实例体系 |
| **Agent 静态能力** | 界面暴露零散能力复选框与「重配向导」 | 由实例角色在新建配对时冻结：`business` 固化全量行情、历史（`1m`/`5m`/`1d`）与账户/下单能力（**不含 `paper_broker`**）；`collection` 固化纯只读全推能力 |
| **仿真 ↔ 实盘切换** | 需修改配对并重装 QMT Agent | 运行时 **二选一路由切换**（`local_paper` ↔ `qmt_counter`），自动平滑重启 Proxy，**QMT Agent 无需任何改动** |
| **交易账本与熔断** | 单账本 `trade.sqlite3` + 全局 `trade_mode` 开关 | 双 SQLite 账本物理隔离：`trade_paper.sqlite3` vs `trade_qmt.sqlite3`；采用 **证书级读写分离**（`writes_enabled` 默认 `False`）拦截只读证书写操作，策略端另配 `enable_execution`；路由切换递增 `route_epoch`，未在新路由完成 `GetAccount` 对账的客户端（含无游标重放与直接下单）统一触发 `OUT_OF_RANGE` / `FAILED_PRECONDITION` 熔断 |
| **全推采集与归档** | 手填 `work`/`archive`、固定 `16:00`、仅状态摘要 | 统一 `storage_root` 自动派生 `work`（盘中 `.dmb` 位于 `work/market`）与 `history`（正式 `.dsb`）；支持配置盘后 `archive_time`（`15:30–23:59`）并按字节同步 `statemonitor.yaml` `SD0930.proctime`；支持展开字典/列表结构的 `qmt-archive-YYYYMMDD.json` 失败明细并「立即重试待补 / 全量重新核对」 |
| **证书与客户端接入** | 仅显示 UUID 与指纹，手工拼装 `client.json` | 支持客户端 **别名（`client_aliases`）**、证书级 **只读 / 可交易** 在线切换、一键生成客户端凭据（私钥收口至管理器私有目录）与 **三类真实可读配置片段**（`WT online.local.json`、`观衡 guanheng.local.json`、`只读账户采集器`，后两类严格只选只读证书） |

#### 关键机制说明

1. **离线本机 HTTP 安全边界**：`ManagerHttpServer` 仅监听 `127.0.0.1` 随机端口；通过单次启动票据（`/?ticket=...`）换取 `HttpOnly; SameSite=Strict` 会话 Cookie，或要求 `X-Qmt-Manager-Token` 请求头，并严格校验 `Host` 与 `Origin`，拒绝跨站访问。
2. **双模式路由物理拦截**：在 `local_paper` 路由下，`TradeServices` 除挂载 `trade_paper.sqlite3` 并启用 `PaperBroker` 外，还会使用 `PaperRouteChannelGuard` 包装底层共享内存通道，物理阻断一切 `TRADE_OPS` 进入 QMT 终端（行情、参考资料与交易日历仍通过共享内存正常保活）。
3. **Guardian 崩溃拉起**：实例开启「崩溃自动拉起守护」且当前处于非人工停止的期望运行态（`desired_running`）时，后台 Guardian 循环检测到 `faulted` 状态后按指数退避策略自动拉起，并在「运行与拓扑」展示守护恢复事件。
4. **实例四标签对称结构**：每个实例统一呈现 **「运行与拓扑」**、**「交易路由与账本 / 数据采集与归档」**、**「QMT Agent 与配对」**（含四步核验进度条）与 **「对外接入与证书」**（仅管理网络参数、mTLS 证书别名与配置片段）。

---

### 三、新增与修改文件索引

#### 1. Proxy 运行时核心（`src/QmtAdapters/proxy/`）

| 文件 | 变更类型 | 变更内容 |
|---|---|---|
| [trade_route.py](../src/QmtAdapters/proxy/trade_route.py) | 新增 | `.manager/trade_route.json` 读写校验、双账本路径解析（`trade_paper.sqlite3` / `trade_qmt.sqlite3` / 旧版 `trade.sqlite3`）与 `PaperRouteChannelGuard` |
| [trades.py](../src/QmtAdapters/proxy/trades.py) | 修改 | 根据运行时路由挂载对应账本并启用 `PaperRouteChannelGuard`；路由托管模式下不再受旧版 `trade_mode` 全局锁拦截，同时完整保留对旧版单账本配对的兼容 |
| [paper_config.py](../src/QmtAdapters/proxy/paper_config.py) | 修改 | 新增 `validate_runtime_paper()`，在不要求 `paper-stock` 虚拟绑定的前提下校验双模式业务实例本地仿真所需行情、参考与日历边界 |
| [paper_ledger.py](../src/QmtAdapters/proxy/paper_ledger.py) | 修改 | 支持对双模式业务配对的 `trade_paper.sqlite3` 进行只读读取与停机归档重置，同时同步更新 `trade_route.json` 中的仿真参数 |
| [server.py](../src/QmtAdapters/proxy/server.py) | 修改 | 在 `ProxyOwner.publish('ready', ...)` 上报当前生效的 `trade_route`，便于管理器识别配置待重启状态 |
| [identity.py](../src/QmtAdapters/proxy/identity.py) | 修改 | 在 `client-registry.sqlite3` 增加 `client_aliases` 表，支持 `issue(..., alias=...)`、`set_alias()` 与 `list_clients()` 返回别名 |

#### 2. Manager 后端、Web UI 与桌面壳（`src/QmtAdapters/manager/`）

| 文件 | 变更类型 | 变更内容 |
|---|---|---|
| [service.py](../src/QmtAdapters/manager/service.py) | 新增 | `ManagerController`（多实例 CRUD、两步建配对、双模式路由切换、四步 Agent 核验/安装、一键客户端证书签发、三类接入配置片段生成、QuoteFactory 启停与回补）、`Guardian` 守护循环与 `ManagerHttpServer` |
| [tray.py](../src/QmtAdapters/manager/tray.py) | 新增 | 基于 Win32 `ctypes`（`Shell_NotifyIconW`）的系统托盘图标与 Edge `--app` 无边框应用窗口拉起（POSIX 下为安全空实现） |
| [web/index.html](../src/QmtAdapters/manager/web/index.html)<br>[web/styles.css](../src/QmtAdapters/manager/web/styles.css)<br>[web/app.js](../src/QmtAdapters/manager/web/app.js)<br>[web/favicon.svg](../src/QmtAdapters/manager/web/favicon.svg)<br>[web/favicon.ico](../src/QmtAdapters/manager/web/favicon.ico) | 新增 | 100% 离线 Web UI（零外部 CDN、无 `.json` 资源文件），提供多实例侧边栏、对称四标签、双模式路由切换、DSB 归档详情展开/重试、浅色/暗黑/跟随系统皮肤、两步新建向导及统一矢量/多尺寸品牌图标 |
| [setup.py](../src/QmtAdapters/manager/setup.py) | 修改 | 新增 `managed_instances`、`collection_configs`、`manager_preferences` 数据表、`migrate_legacy()` 自动迁移与 `create_pair_with_collector()` |
| [capabilities.py](../src/QmtAdapters/manager/capabilities.py) | 修改 | 新增 `business_profile()` 与 `describe_static_capabilities()`；将 `tkinter` 导入延后至旧组件初始化，支持无 Tcl/Tk 环境运行 |
| [collection.py](../src/QmtAdapters/manager/collection.py) | 修改 | 支持统一 `storage_root` 与 `archive_time`（联动修改 `statemonitor.yaml` `proctime`），新增 `list_archive_receipts()` 与 `retry_archive()` |
| [runtime.py](../src/QmtAdapters/manager/runtime.py) | 修改 | 状态输出增加 `active_trade_route` 与 `last_error`；新增 `ProxyRuntime.switch_trade_route()` |
| [autostart.py](../src/QmtAdapters/manager/autostart.py) | 修改 | 新增 `manager_enabled()` 与 `configure_manager()`，管理管理器自启快捷方式（`--minimized`） |
| [configuration.py](../src/QmtAdapters/manager/configuration.py) | 修改 | 新增 `qmt.manager-settings.v3` 多实例脱敏配置导出与解析（兼容 `v1`/`v2`） |
| [desktop.py](../src/QmtAdapters/manager/desktop.py) & [qmt_manager.py](../src/QmtAdapters/qmt_manager.py) | 修改 | 替换为单实例锁 + Web/托盘壳，支持 `--minimized`、`--no-browser`、`--no-tray` 与 `--port` 参数 |

#### 3. 打包清单、测试与文档

| 文件 | 变更类型 | 变更内容 |
|---|---|---|
| [qmt_manager_build.py](../scripts/project_support/qmt_manager_build.py) | 修改 | 将 `proxy/trade_route.py`、`manager/service.py`、`manager/tray.py`、`examples/account_monitor.py` 及 `manager/web/{index.html,styles.css,app.js,favicon.svg,favicon.ico}` 纳入发行源码清单 |
| [test_multi_instance_manager.py](../tests/integration/qmt_cpp_adapters/test_multi_instance_manager.py) | 新增 | 覆盖 HTTP 安全边界、旧版迁移、两步向导与四步 Agent、真实 mTLS gRPC 双路由切换与 `OUT_OF_RANGE` 熔断、`storage_root`/`archive_time`/待补重试、别名与配置片段及 Guardian 故障拉起 |
| [overview.md](overview.md)、[extension-modules.md](extension-modules.md)、[qmt-setup.md](qmt-setup.md)、[qmt-market-collection.md](qmt-market-collection.md)、[README.md](README.md) | 修改 | 同步更新架构概览、模块索引、部署指引与版本演进记录 |

---

### 四、验证记录与向后兼容说明

1. **向后兼容性**：
   - 未生成 `.manager/trade_route.json` 的旧版配对，或 `account_id == "paper-stock"` 的旧版纯仿真配对，均继续沿用原单库 `trade.sqlite3` 与 `trade_mode` 控制逻辑，所有已有测试无需改动即可通过。
2. **已运行验证**：
   - 本地集成测试与打包测试（含 [test_multi_instance_manager.py](../tests/integration/qmt_cpp_adapters/test_multi_instance_manager.py)、[test_paper_broker.py](../tests/integration/qmt_cpp_adapters/test_paper_broker.py)、[mock_qmt/test_contract.py](../tests/integration/qmt_cpp_adapters/mock_qmt/test_contract.py)、[mock_qmt/test_collection.py](../tests/integration/qmt_cpp_adapters/mock_qmt/test_collection.py)、[test_trades.py](../tests/integration/qmt_cpp_adapters/test_trades.py)、[test_network_sdk.py](../tests/integration/qmt_cpp_adapters/test_network_sdk.py)、[test_qmt_manager_build.py](../tests/tools/test_qmt_manager_build.py)）全部通过。
   - Web 前端 `node --check` 语法检查、`launch.py` 同款管理器导入冒烟检查以及 `docs/*.md` 仓库链接校验均全部通过。
   - Windows 专属 GUI/原生二进制能力（`Shell_NotifyIconW` 系统托盘交互、Edge `--app` 窗口拉起、`QuoteFactory.exe` 原生进程与真实 QMT 终端 Python 3.6.8 采集）待在目标 Windows QMT 环境实机核验。

---

### 五、安全加固与多实例隔离修正（评审闭环）

针对首轮代码评审中发现的实盘写权限边界、无游标切换熔断、多实例资源争用与采集停机问题，完成以下加固：

1. **证书级读写分离（`writes_enabled`）与只读默认**：
   - [identity.py](../src/QmtAdapters/proxy/identity.py)、[pair.py](../src/QmtAdapters/proxy/pair.py) 与 [service.py](../src/QmtAdapters/manager/service.py)：内置客户端（`client.pem`）固定只读，新签发证书默认 `writes_enabled=False`；新增 `identity.set_writes()` 支持在线切换已签发证书写权限并写入审计日志，且在同一 CSR 重签与 `rotate` 轮换时完整保留原写权限及原 `binding`/`download` 绑定。
   - [trades.py](../src/QmtAdapters/proxy/trades.py)：`TradeServices.authorize` 与 `PlaceLimitOrder`/`CancelOrder` 入口在路由托管模式下强制校验 `writes_enabled is True`，在查询行情/写库之前拒绝只读证书下单或撤单（返回 `PERMISSION_DENIED`）；同时恢复 `trade_mode.unavailable_reason` 与仿真 `paper_fault` 下单拦截，并确保仅在下单路径校验回报就绪，柜台回报中断期间仍允许撤单（`CancelOrder`）。
   - 管理器签发私钥统一存放在管理器私有状态目录下并从 `bootstrap` 返回中剥离；三类配置片段（`WT`、`观衡`、`只读账户采集器`）对齐各自宿主实际读取字段，后两类强制只允许选取只读证书，且在实例创建/换绑/启动/导入写路径提前落盘 `observer-account-<id>.json` 与 `public-capabilities-<id>.json`，消除 `GET /snippets` 写盘副作用。
2. **路由代际（`route_epoch`）全链路持久化隔离、两阶段切换提交与零写入基线缓存**：
   - [trade_route.py](../src/QmtAdapters/proxy/trade_route.py)、[runtime.py](../src/QmtAdapters/manager/runtime.py)、[server.py](../src/QmtAdapters/proxy/server.py) 与 [trades.py](../src/QmtAdapters/proxy/trades.py)：路由切换绑定唯一 `pending_generation` 与 `committed_generation`，严格先停旧代、`switching` 过渡拉起新代、等待新代 `state=='ready'`（`START_READY_TIMEOUT_SECONDS` 放宽至 `30s` 以适配冷启动）且核对目标路由并将 `commit_switch()` 纳入异常处理提交，失败回滚写停机标记后短暂轮询等待新代释放独占锁；**Proxy 写入准入（下单/撤单）同步锁定磁盘已落盘为 `switch_state=='committed'` 且 `committed_generation` 匹配**后才开放。路由已提交生效后，若派生公开文件（`observer-account-*.json` 等）同步失败，接口保留已生效路由并在响应 `warnings` / `sync_warning` 单独提示告警，前端按告警吐司展示；管理器启动自检自动收敛孤立 `switching` 状态（对应代已就绪且路由一致则补提交，否则停掉并置为 `failed`）并写入守护运维事件留痕（`route_auto_committed` / `route_switch_interrupted`）；前端顶部路由胶囊区分「切换中 / 未确认 / 已生效」，默认首页增加未确认告警卡片与一键跳转恢复入口，`runAction` 收到操作响应后先以返回实例状态即时刷新界面再独立刷新全局 `bootstrap`（防止刷新失败导致界面仍停留在旧路由）；损坏路由文件直接报错，`trade_route.update_paper_broker()` 在实例锁内保路由、保代际只改仿真参数。
   - 账本库新增 `client_reconciliations` 表与 `events.route_epoch` 列（配合内存缓存实现稳态零写盘，仅对账位或代际变化时写库）。切路由递增 `route_epoch` 后，客户端必须按新代际完整校验并完成 **资金、持仓、委托、成交** 四项基线查询才放行续传与下单，`柜台 → 仿真 → 柜台` 往返切回时旧代际游标续传统一返回 `OUT_OF_RANGE`。
3. **多实例物理隔离、并发原子创建与移除保护**：
   - [service.py](../src/QmtAdapters/manager/service.py) 与 [setup.py](../src/QmtAdapters/manager/setup.py)：创建、改绑或保存网络/采集配置时在统一跨实例互斥锁（`_create_lock -> _inst_lock`）下串行校验同机 `(QMT 目录, 模型名)` 唯一性、采集目录互斥、实例端口不重复及真实 `socket.bind` 可用性（含 `0.0.0.0`/`::` 全网卡检测）；`create_instance` 与 `save_collection_settings` 引入 `.creating-*.lock` 与 `.claiming-collection.lock`（`O_EXCL`）原子占位，前置拒绝已存在配对目录与既有 `collection.json`，先安全写盘再提交数据库并支持失败回滚（不覆盖或删除原文件），且禁止在 `QuoteFactory` 运行中切换采集目录；`delete_instance` 禁止移除 `QuoteFactory` 运行中的采集实例；`rebind_managed_pair` 同步维护 `instances` 登记表。
   - [accounts.proto](../proto/qmt/proxy/v1/accounts.proto)、[service.py](../src/QmtAdapters/manager/service.py)、[account_monitor.py](../src/QmtAdapters/examples/account_monitor.py) 与 [qmt_manager_build.py](../scripts/project_support/qmt_manager_build.py)：将 `account_monitor.py` 纳入发行源码清单并生成绝对路径采集命令；在 `AccountObservation` 携带实际生效 `account_environment` 与 `route_epoch`，持续运行的只读账户采集器自动跟随 Proxy 路由切换刷新快照 `environment` 与 `scope`，并直接丢弃跨越切换/部分失联的混合轮次样本。
4. **全推采集与归档加固**：
   - [collection.py](../src/QmtAdapters/manager/collection.py) 与 [collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py)：`archive_time` 严格限定为 `15:30–23:59` 防止盘中误归档；`prepare()` 按字节定位 `SD0930:` 并精确更新其 `proctime`（保持原文件 `\r\n` 换行不变，缺失 `SD0930` 时显式报错）；兼容 `dict`（`<sym>/<period>`）与 `list` 两种归档失败结构；手动补数自动挂载生成协议桩。
   - 启动 `QuoteFactory` 包装进程先占用工作区独占锁并在 Windows 下设置 `CREATE_NEW_PROCESS_GROUP`；停止时写 `quotefactory.stop`、发送 `CTRL_BREAK_EVENT`，`publish_day` 在标的处理循环内感知停止标记并即时持久化已归档进度后提前退出，外层管理器等待 `35s`（大于内层 `25s` 收尾预算）后再兜底清理进程树，并校验 PID 存活状态。
5. **守护并发锁、唤醒票据与无 Tk 发行检查**：
   - [service.py](../src/QmtAdapters/manager/service.py)：引入每实例 `RLock`，Guardian 与手工启停/切路由/参数保存串行并在加锁后重新核对期望运行态；Guardian 对直接启动抛错及「拉起后未稳态运行即再次崩溃」两类失败均累计退避，连续 5 次自动熔断暂停（持续 `ready` 10 分钟或手动启动清零）。
   - [desktop.py](../src/QmtAdapters/manager/desktop.py)、[qmt_manager.py](../src/QmtAdapters/qmt_manager.py)、[tray.py](../src/QmtAdapters/manager/tray.py)、[autostart.py](../src/QmtAdapters/manager/autostart.py) 与 [service.py](../src/QmtAdapters/manager/service.py)：`.manager-server-<hash>.json`（端口与本机 Token）迁至当前用户私有目录（Windows 为 `%LOCALAPPDATA%\Guanheng\QmtProxyManager`，POSIX `0600`），依赖系统用户目录 ACL 保护；唤醒已运行管理器通过 `POST /api/system/ticket` 签发有效期 60 秒的单次票据；开机/桌面启动失败会写入日志并在 Windows 弹出 `MessageBoxW`；新增统一离线品牌图标（[favicon.svg](../src/QmtAdapters/manager/web/favicon.svg) 与含 16/32/48/256 层的 [favicon.ico](../src/QmtAdapters/manager/web/favicon.ico)），接通 Web 顶栏与标签页、Edge `--app` 窗口、Win32 系统托盘与自启 `.lnk` 快捷方式图标。
   - [launch.py](../src/QmtAdapters/distribution/launch.py) 与 [web/app.js](../src/QmtAdapters/manager/web/app.js)：移除发行自检对 `tkinter.Tcl()` 的依赖；兼容字典形 `qmt_agent_link.state == 'ready'`；3 秒轮询在表单聚焦或存在未保存改动时跳过重绘，实例改名与移除收纳进顶部 `⋯` 菜单；`import_config` 自动认领导出的孤立合法配对并上报缺失目标的模板。
