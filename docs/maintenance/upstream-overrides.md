# 上游差异登记

> 源码交付范围：本页标注的外部历史/待归仓路径用于追溯原记录，未随本次源码提交。其旧通过记录不授当前入口可复现资格；当前构建与运行以对应永久源码及正式安装手册为准。

类型：维护台账。权威范围：需要长期保留的核心覆盖及退出条件；实际 Git 差异由对应上下游基线生成。

当前任务约束（2026-10-21，含后续澄清）：用户要求保持 WT 原架构、通过适配接入。确需修改框架源码时，先提交必要性、替代方案、范围、风险、验证与回滚说明，经用户明确批准后实施；批准前相关文件只读。以下 CORE-001–006 涉及的 12 个既有上游源码差异已冻结，归属、必要性及外置/退出方式待逐项复核并提交用户决定。登记和既有测试结果分别证明当前实现及行为，架构接受状态仍为待审。活动范围见[当前目标](../roadmap/TARGET.md)。

每项记录：上游文件/符号、需要保留的行为、现有接口不足、最小修改、下游提交、回归入口、关联规格/ADR、上游提案或已修复版本、退出条件与维护者。

2026-10-21 后续批准：用户明确批准仅保留 CORE-004 构造初始化 `_check_time(false)` 一行；普通配置行为保持（审批记录归 Git 历史与 `config/native-reader-sources.json`）。其余项仍冻结，首轮统一冻结描述由此处作该单项例外更新。

已有上游自身的功能属于上游基线；文档、规则和维护工具的下游差异另通过 Git 识别。核心兼容修改登记如下，实际发行关联其已验提交。

| ID | 上游文件/符号 | 下游要求与依据 | 回归入口 | 上游状态与退出条件 | 维护者 |
|---|---|---|---|---|---|
| CORE-001 | `src/Includes/WTSDataDef.hpp` 全局命名空间 | C++17 与 Windows RPC `byte` 共存；移除全局 std 导入，将 min/max 限定到 wtp，vector 明确命名；WtExeFact 两个 VWap 源文件及头文件显式使用 std 类型/函数 | `tests/native/test_header_namespace.cpp` 及实际 WtCore 构建 | 未提交上游；上游提供等价修复并经回归后退出自有差异 | 原生构建维护者 |
| CORE-002 | `src/WtDtHelper/WtDtHelper.cpp::store_bars` | 历史发布须得到真实写入结果；校验输入并传播目录创建/写入失败 | `tests/integration/market/test_market.cpp` 磁盘失败与原生回读 | 未提交上游；等价错误传播经回归后退出 | 数据维护者 |
| CORE-003 | `src/WtDtHelper/WtDtHelper.h/.cpp::read_dsb_bars_limited` | 不可信历史在解压/分配前校验格式、ZSTD 声明大小和 Bar 预算；保留既有 ABI，新增有界入口供 C++/Python 共用 | market 超大声明负向与 business 原生跨语言回读 | 未提交上游；上游提供等价有界 ABI 并迁移消费者后退出 | 数据维护者 |
| CORE-004 | `src/WtCore/ParserAdapter.cpp::ParserAdapter` | initExt 路径需要确定的时间检查默认值；构造时初始化 `_check_time=false`，普通 init 继续读取配置 | `tests/integration/runtime/` 真实 WT adapter 快照链路 | 未提交上游；等价完整初始化经回归后退出 | 运行维护者 |
| CORE-005 | `src/WtDataStorage/WtDataWriter.h/.cpp` 映射与线程生命周期 | 映射创建/写入/活动时间、checker 过期/释放、归档及停止清理共用递归生命周期门；块指针在保护内验证；先关闭准入/唤醒队列，门外回收 task/archive/checker 后清理；原子终止标记、重复停止与工厂派生删除保持资源释放完整；初始化配置固定过期及检查预算并严格校验原值；清理重试每轮关闭映射、锁外可停止唤醒等待 | `tests/integration/minute/` 实际六类映射过期/重映射、并发写入/停止、占用文件导致清理失败时及时停止、清理后重映射、配置异常原值及原生分钟场景 | 未提交上游；上游提供等价生命周期互斥、队列退出和资源释放并经回归后退出 | 数据维护者 |
| CORE-006 | `src/WtCore/TraderAdapter.h/.cpp::restoreRetainedChannel/invalidateRetainedChannel` | 保留原运行投影，同交易日、原完整初始化及连续补发后恢复真实ready；统一非虚资格撤销与Close lost，ready/lost以快照列表分发，成功lost不重送、异常lost保留待重试，未确认期间禁止恢复；isReady结合实际在线状态。保持ITraderApi/Spi ABI，原持仓/统计归约器唯一，WtCore对象布局变更须匹配重编 | `tests/integration/runtime/` 真实 ready/lost/补发/ready2、初始及恢复ready重入隔离、lost异常/重试和stop幂等链 | 未提交上游；上游提供等价受管恢复/隔离接缝并验证后退出；来源连续性证明由接入层提供，lost为幂等控制通知而非恰好一次 | 执行维护者 |

新增核心差异前核对[上游规范](../development/upstream.md)，随实际提交登记；升级时逐项复核。退休项保留历史记录与后继依据。

## CORE-007：受管 CTA 生命周期

用户条件授权经固定上游和独立复查满足后实施，最终要求见[原生策略受管退出](../specs/native-cta-shutdown.md)。Runner三文件、CTA/ticker四文件、base两文件、parser两文件、DtMgr两文件与CtaStrategyMgr.h共14文件。复用现有stop/join及pool语义，新增配置默认false；仅受管CTA空交易取得本轮验收资格。类布局变化要求全体消费者重编，插件虚接口/导出ABI保持。回归见 `tests/integration/runner_shutdown/`。上游提供等价完整关闭链后复验并退出该覆盖，生产未发布。

## CORE-008：随机Reader空历史输出计数

用户明确批准空历史输出计数单项修正并要求中文注释。仅 `WtRdmDtReader.cpp::indexBarFromCacheByCount` 空分支设置 `count=0`、原因注释和括号；不改变正常索引、类布局、线程/锁或文件格式。未发布、未提交上游；上游获得等价修正且空/混合/正常回归通过后退出此覆盖。维护者：数据接入。

## CORE-009：券商订单完整查询同步

用户明确批准订单同步两文件覆盖。仅 `TraderAdapter.h/.cpp` 增加 `order_context=query_first` 路径，要求既有已批准 `position_by_query`；缺省/native保持。完整查询发布原订单表/余量和订单统计，迟到成交不再扣查询余量，自有独立订单投影退出。原 `cancel`/`doCancel` 正文、频率缓存及 `ITraderApi` 虚接口保持。上游提供等价可选查询权威模式并通过全部相关链路回归后退出此覆盖。维护者：执行接入。

## CORE-010：显式Writer生命周期与映射同步

QMT 独立构建入口也使用同一份已登记补丁，在构建目录生成 `WtDataStorageLifecycle`。模块供 QuoteFactory 写入实时分钟块。[构建接线](../../src/QmtAdapters/writer-lifecycle.cmake) · [Writer、Reader 与 CTA 分钟回调探针](../../tests/integration/qmt_cpp_adapters/minute_host.cpp)

用户明确批准显式 Writer 生命周期覆盖的开发与隔离验收。仅 `WtDataWriter.h/.cpp` 相对固定原版形成自有受控覆盖，旧CORE005工作树差异保持冻结。默认 `WtDataStorage` 原DLL保留，显式 `WtDataStorageLifecycle` 选择适配；原聚合与文件格式沿用。统一覆盖入口为 `integrations/wondertrader_lifecycle/writer-lifecycle.patch`。上游提供等价生命周期/映射同步且对应主路径和并发回归通过后退出覆盖。维护者：行情存储接入。

## CORE-011：显式股票执行单元借用引用配对

用户明确批准这3个框架文件，仅 `WtStockMinImpactExeUnit.h/.cpp`、`WtExeFact.cpp` 新增同类构造模式和工厂名 `WtStockMinImpactBorrowedExeUnit`；集中覆盖为 [stock-reference.patch](../../integrations/wondertrader_stock_reference/stock-reference.patch)，已在三文件原字节的LF副本上实际应用并逐内容核对；原名和缺省构造保持原行为。适配路径对 `get_minOrderQty` 临时借用的基础资料不再 release，原 `init`/析构长期引用仍按原逻辑配对。上游提供等价借用引用配对并经相同生命周期及业务回归后退出本覆盖。维护者：执行接入。

## CORE-012：已达持仓时接纳新的绝对执行目标

用户明确批准仅修改现有 runtime overlay 的 `WtStockMinImpactExeUnit.h/.cpp`；每条股票执行 policy 新增严格 bool `replace_equal_position_target`，缺省 false 保持原提前返回，显式 true 时即使新目标等于当前可卖持仓也更新原 `_target_pos`，再由原 `do_calc` 核总量、活动单、T+1、资金和数量。当前覆盖与 CORE-011 合成保存在 [stock-reference.patch](../../integrations/wondertrader_stock_reference/stock-reference.patch)。上游提供等价目标替换语义并通过同组回归后退出本覆盖。维护者：执行接入。

## CORE-013：受管 CTA 原生状态按变化保存

用户 2026-11-15 批准。仅在 `CtaStraBaseCtx.cpp::save_userdata/save_data` 和 `WtEngine.cpp::save_datas` 接入自有保存器。受管宿主缺省及显式 `native` 保留原行为，`on_change` 按原 JSON 字节和文件身份跳过重复写入，改动随正常重启生效。ABI、文件路径和格式沿原实现。见[私有持久化规格](../specs/wt-private-persistence.md)。维护者：执行接入。上游提供等价保存接口并通过原写入边界、失败重试及配置回归后退出该覆盖。

## 两个 Porter 的 QMT 历史加载

`WtPorter/WtRtRunner.h/.cpp` 和 `WtBtPorter/WtBtRunner.h/.cpp` 在配置时选择 `history_loader.source`。缺省与 `native` 使用原回调。显式 `qmt_proxy` 通过已有加载器虚接口同步供数，C++ 客户端和构建入口位于 [QmtAdapters](../../src/QmtAdapters)。两个 Runner 布局有变化，构建时须与所属宿主重新链接。原有 C 导出和加载器虚接口保持兼容。

实盘仅在 `data.history_loader.source=qmt_proxy` 时选择 `ReaderQmtHistory`。该动态模块在构建 `WtDataReader.cpp` 时启用 `QMT_READER_HISTORY_CUTOFF`，沿用 WT 本地实时分钟块和同一存储格式，并在读取加载器整窗时按查询分钟裁剪历史前缀、合并已闭合的实时段。`WtDataStorage` 的缺省 Reader 构建不启用此定义。

回放仅在 `replayer.history_loader.source=qmt_proxy` 时启用 `HisDataReplayer.h/.cpp` 的来源检查和时钟约束。模拟时钟只可读取已闭合的 K 线，失败的 RPC 释放未填满的缓存槽并保留重试能力。按日读取 Tick 时，完整空集可以合成 Tick，来源失败则停止回放并记录失败，避免发布正常结束回执。原生回放模式继续沿用原规则。

用 [mTLS 历史探针](../../tests/integration/qmt_cpp_adapters/history_rpc.py) 验证后端分页和状态，用[原生历史宿主探针](../../tests/integration/qmt_cpp_adapters/history_host.cpp)验证 Reader 实际注册、裁剪、迟订证券、真实或合成 Tick 与失败分支。上游提供等价的实例内 C++ 加载、可见时点和来源约束后可退出覆盖。维护者为 QMT 接入。

## QMT Proxy 交易插件的同步登录回调

`WtCore/TraderAdapter.cpp::run` 在交易配置 `module: TraderQmtProxy` 下先置登录中，再调用连接并检查同步回调完成后的就绪状态。重复启动已就绪通道返回成功。登录或初始查询失败时断开该通道并返回失败。原生通道管理器会继续启动其他通道，应以该通道的就绪状态核对成功。插件在查明挂单归属或日切时重新发布四项基线。该模块在再次登录时清理旧持仓数量、订单、成交引用和未决统计，随后由完整查询重建。空持仓快照也可进入初始化流程，发布此前持有而当前已无的证券的零持仓。类布局和导出 ABI 保持兼容，其他模块沿原启动和回报路径。标准入口覆盖拒绝、重复启动和旧模块，跨日及同日基线重建使用 mTLS 替身验证。[交易宿主启停探针](../../tests/integration/qmt_cpp_adapters/trader_host.cpp) · [交易回报恢复探针](../../tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py)

上游具备等价的同步回调及完整基线重建契约后可退出覆盖。维护者为 QMT 接入。

### wtpy HFT 受管停机

`WtPorter` 增加显式 `shutdown_hft_porter` 入口。在线策略停止派发后由自身控制线程调用，依序回收行情接收、HFT 时钟和 Trader 回报线程。旧 `release_porter` 行为沿用；没有使用受管入口的宿主仍按原调用运行。此覆盖需要重新构建 `WtPorter.dll`。
