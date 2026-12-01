# 按职责配置数据存储位置

类型：功能规格。状态：accepted。所有者：部署配置维护者及各存储模块。统一配置解析、原入口接线、研究输入读取和每日清理已实现并进入本机采用；逐项数据迁移仍在执行，金融完整冷启动尚未演练，状态沿[整理方案](../migration/data-storage-consolidation-plan.md)登记。

## 背景与目标

当前采集、日线任务、Native、回测CLI和观衡已有路径配置，但配置入口分散，部分研究脚本还直接写机器路径。只登记两个大目录无法约束实际写入，也无法保证生产者与读取者使用同一位置。

本方案用一个环境存储配置决定物理位置，用模块固定的文件结构决定根下如何组织。正式行情沿用现有E盘主根，D盘已采用账本和正式报告原位保留；开发、测试、普通研究与可重建产物使用独立工作根。精确现址和迁移例外沿[完整整理方案](../migration/data-storage-consolidation-plan.md)的私有环境清单。

复用[原生能力目录](../development/wondertrader-capabilities.md)的WT-D02行情Writer及WT-B01回放输出，保持DSB、原生策略状态、通信Journal和正式归档格式。新增职责仅为配置解析、路径校验及向原有字段接线。长期决策见[ADR-0036](../architecture/adr/0036-storage-path-configuration.md)。

实际操作及执行器边界见[存储配置与逐项整理](../runbooks/storage-lifecycle.md)。

## SPC-R1 唯一配置与生效边界

环境维护一份受控的 `storage-layout.json`，仓库保存脱敏字段说明，机器现址实例保存在受控环境。配置自身的路径由启动参数 `--storage-config` 或启动环境变量 `GUANHENG_STORAGE_CONFIG` 显式指定；两者同时存在时必须指向同一规范路径。缺失、冲突或未知schema时，在业务写入前报错。

配置由部署入口一次读取，解析后生成现有模块配置、CLI参数及观衡环境变量。同一部署记录配置路径、原字节SHA和解析后的角色路径；进程使用该次部署快照，生效方式为正常关闭后重新部署/启动。行情回调和逐文件写入路径不重复读JSON，不增加跨进程存储服务。

首次接线范围固定为当前WT七角色手动组、共享其配置的四角色登录恢复入口及正式观衡入口。两套仍活动的旧Preview独立实例沿现行配置和可写状态原位保留，精确保护清单继续适用；它们不注入主实例路径，也不参加主实例路径一致性比较。后续采用其它实例时单独明确范围，本轮保持既有运行责任。

原有 `storage_root`、`output_directory`、`allocation_root`、环境变量等保留其组件接口，来源统一为配置解析结果。派生配置中的路径偏离该结果时，部署校验失败。历史不可变任务、归档与恢复证明继续使用原冻结身份；配置升级不重写历史文件。`backtest-current/STORAGE.json`继续记录正式采用关系，由切换流程核对和维护。

## SPC-R2 字段、子目录和写入职责

以下为v1完整字段约定。点号表示JSON嵌套，`schema` 固定为 `guanheng.storage-layout.v1`。已启用职责的路径字段必须是非空字符串。表中“绝对”字段必须是规范化绝对路径；“相对”字段只相对指定根解析，禁止盘符、绝对路径和 `..` 越界。各层未定义字段均报错，防止拼写错误静默生效。股票索引/读取库、工作分区和维护扩展按调用职责启用；缺失角色的入口直接停止。历史执行恢复仍可读取当时冻结的基础配置。

| 配置字段 | 位置类型及内容 | 写入方与目录内规则 |
|---|---|---|
| `market_root` | 绝对；正式行情及其正式消费资料主根 | 本机沿用E盘现有主根；本表market子项相对它解析 |
| `market.native_store` | 相对market_root；原生行情仓 | 原采集Writer；保留 `his/min1`、`his/day`、`his/snapshot`、`rt`及原标记/映射文件 |
| `market.stock_catalog` | 相对market_root的文件；正式股票历史来源索引 | 历史准备入口显式读取；索引记录的DSB、sidecar和导入收据一起归正式行情owner管理，现有来源根保持原址 |
| `market.history_reader` | 绝对文件路径；合格DSB原生读取库 | 独立于行情根选择正式采用程序的位置；读取端核既有制品SHA与ABI，不因改配置替代制品采用 |
| `market.publication` | 相对market_root；正式日线发布 | 原发布者；`CURRENT.json`、`generations`及原锁文件；读者使用同一指针 |
| `market.observation` | 相对market_root；观察事实与调度状态 | 观察owner；`objects`、catalog/collection/scheduler数据库及原状态文件 |
| `market.watchlist` | 相对market_root；个人自选 | 原个人偏好owner；沿原格式保存，读取端绑定同一根 |
| `market.strategy_history` | 相对market_root；策略观察历史 | 原策略观察owner；沿原逻辑实例与历史格式保存 |
| `account_root` | 绝对；已采用账户私有持久状态根 | 本机沿用D盘原根；Native、分账、通信及恢复各自保持原owner |
| `formal_reports_root` | 绝对；用户指定正式回测归档 | 原WT回测父责任；`<run-id>/`内保存原生结果及完成证明 |
| `work_root` | 绝对；非正式开发与研究工作根 | 下面工作分区表规定全部新任务输出位置 |
| `daily.task_root` | 绝对；当前已采用日线任务根 | 日线owner；原日/修订目录、请求、输入、槽及归档保持格式 |
| `daily.raw_store` | 绝对；当前已采用来源原件仓 | 原来源owner；来源JSON/CSV、原请求身份及内容索引沿原结构 |
| `reference.calendar` | 绝对文件路径；已采用交易日历 | 原参考资料维护流程；原内容身份和消费者保持 |
| `reference.exceptions` | 绝对文件路径；已采用日历例外 | 同上；与日历按原合同校验 |
| `runtime_root` | 绝对；已采用正式运行资产主根 | 本机沿用现有E盘运行资产位置；与行情根可相同，具体子树职责分别校验 |
| `runtime.wt_entry`、`runtime.wt_service` | 相对runtime_root；WT稳定维护入口及服务组定位 | 原部署工具；只保存正式采用定位及配置，保留原生命周期 |
| `runtime.observer_entry` | 相对runtime_root；观衡稳定维护入口 | 原观衡部署工具；保留原profile与采用记录 |
| `runtime.control` | 相对runtime_root；现有WT控制记录根 | 原服务控制owner；保留历代身份，按原协议生成新代 |

`runtime.control`登记主控制树。现行部分角色在早期采用的独立位置持续写入；`runtime.adopted_components`逐项登记这些正式写入位置，目录及文件类型如下。它们是当前正式角色的明确配置，按首次接入原位原则保留；禁止把它们一律改成主控制树。v1固定角色与字段如下，缺项或额外角色报错：

| runtime.adopted_components下的角色 | 必填路径字段及含义 |
|---|---|
| `hpr`、`security_reference`、`batch`、`account_read`、`analysis_read` | `control_root`原Host控制记录、`pair_directory`原配对及通信持久目录 |
| `collector`、`collection_history`、`quotes`、`daily_history`、`account_observation`、`financial_quotes` | `control_root`原组件控制/发布目录；account_observation保留原账户观察输出 |
| `analysis_window` | `directory`原分析窗口生产目录、`auxiliary_directory`原持续辅助资料目录，均为绝对目录；`publication`为独立发布文件的绝对路径；只读seed仍沿原冻结输入 |
| `trade` | `pair_directory`原交易配对与通信目录；其control_root从account_root/trade-control派生 |

执行control_root从account_root/execution-control派生；服务组及Host其它原生控制子目录沿其现有服务配置的固定关系，部署时逐项比对。当前仍在旧QA位置运行的正式角色在私有候选中明确登记，实际身份是正式采用数据；普通测试输出必须使用work_root/tests。外部路径名称含QA不构成清理依据。

账本根固定子目录为 `allocation`（分账）、`native`（组合/策略/变量及原生输出）、`qmt`（通信Journal）、`runtime-control`、`trade-control`、`execution-control`（各自控制和恢复证明）。`native`内部沿原WT配置与结构，保持portfolio、stradata、userdata、outputs等实际文件的原身份。

工作根使用下表固定分区；这些名称是目录合同。任务ID、实验ID、证券代码、日期和run-id是业务标识，必须校验为单一路径段；用户给出的名称不能改变根或穿越到其它目录。

| work_root下的路径 | 保存内容 | 收尾与保留责任 |
|---|---|---|
| `development/<task-id>/` | 开发试验、临时脚本、非正式输入输出 | 开发任务保留必要证据，清理可重建部分 |
| `tests/<task-id>/` | 模拟行情、测试数据库、回归及故障现场 | 测试任务保留最小结果与独有首错证据后收尾 |
| `build/<task-id>/` | 编译、打包、隔离安装验证 | 构建任务保留必要制品与收据后清理；旧已采用安装继续保护 |
| `research/<topic>/<experiment>/` | `reports`结论、`source`代码身份、`inputs`必要输入、`results`复现结果、`scratch`中间产物 | 普通研究与原生WT回测放这里；scratch任务结束清理，必要复现材料保留 |
| `research/_inputs/sha256/<digest>` | 已完成普通研究共享不可变输入 | 按完整共享清单与内容摘要管理；活跃研究及正式归档排除 |
| `evidence/<task-id>/` | 最小验证证据与必要历史材料 | 对应任务维护保留用途及引用关系；按清单转存或退役 |
| `cache/<tool>/` | 可重建工具缓存 | 该工具确认无引用、无活跃使用后清理 |

文件扩展名不决定正式身份。DSB是行情的一种格式；来源JSON/CSV、CURRENT与generation、原请求/输入、参考资料、恢复证明同样可能是正式数据。SQLite的WAL/SHM、原生映射文件及原子写临时文件跟随对应owner，清理工具不能按后缀批删。

现有安装、供应商缓存、共享解释器、证券资料、历史价格仓和恢复原件中的外部路径由原采用/冻结记录管理；精确保护清单是本次方案的组成部分。它们不因统一配置而复制、重建或改写路径。新软件安装仍遵循既有软件目录规范；安装位置由原安装流程明确提供，不从行情根推测。正式运行资产子树只保存正式采用资产及状态，候选安装验证放工作根build分区。

## SPC-R3 现有字段如何接入

| 现有入口或字段 | 统一配置来源与接入要求 |
|---|---|
| collection.storage_root、minute_native.storage_root、Native writer.path | 同一解析后的 `market.native_store`；复用现有Writer/Reader一致性校验，保留basefiles等原模块输入 |
| daily.directory、daily.raw_store、template.publication_directory | 分别取 `daily.task_root`、`daily.raw_store`、`market.publication`；旧previous_requests、previous_inputs及cache_seed保留原冻结引用 |
| 日线消费者CURRENT定位 | `market.publication/CURRENT.json`；生产与消费同一解析结果 |
| Native output_directory、shared_account_storage.allocation_root、通信journal | 分别为 `account_root/native`、`account_root/allocation`、`account_root/qmt/communication.sqlite`；结合原采用证明校验 |
| GUANHENG_BACKTEST_ARCHIVE_ROOT | `formal_reports_root`；与原STORAGE采用记录核对，观衡只读消费 |
| WT正式归档CLI --work-root | 用户已指定正式归档时取 `formal_reports_root`；完成资格仍由WT父责任授予 |
| 普通研究WT CLI --work-root | 取所属 `work_root/research/<topic>/<experiment>`；研究运行目录沿原CLI结构生成，默认WT官方查看器 |
| GUANHENG_OBSERVATION_ROOT、GUANHENG_WATCHLIST_ROOT、GUANHENG_LIVE_STRATEGY_HISTORY_ROOT | 分别取market.observation、market.watchlist、market.strategy_history |
| template.calendar及例外路径 | 取reference中的对应文件；首次接入原位核对内容摘要 |
| WT、观衡维护与服务组profile选择 | 由runtime角色解析结果选择现有DEPLOYMENT/profile，保留原服务组和权限范围；配置文件内部既有私有连接不迁入存储配置 |
| 现行各组件control_root、pair_directory及分析producer目录 | 由runtime.adopted_components对应固定角色字段注入；execution/trade控制根从account_root派生；保留原配对身份和控制代，不能新建配对替换原件 |
| 分析producer.publication、Native data.store.daily.publication.publication_file及策略market_window.path | 同取runtime.adopted_components.analysis_window.publication；沿原分析窗口文件身份，与统一日线market.publication具有独立内容合同 |
| 开发、测试、研究、证据及构建入口 | 显式接收同一存储配置及任务身份，在工作分区写入；已有独立测试临时根接口由任务入口注入 |

存储解析只在实际创建或读取业务根的公共入口接入；旧模块保持其明确路径接口。删除源码与脚本中的机器盘符常量、相对cwd默认写入及多套默认根。隔离测试可使用独立测试配置，其正式角色指向测试夹具根，写入全部留在隔离环境。正式入口的单项路径覆盖必须与统一配置一致，否则启动失败。

## SPC-R4 校验、迁移及恢复

部署时解析路径并核实际链接目标。正式存储子树与开发测试子树不能交叠；同一根下不同角色子树不能互相覆盖。market_root与runtime_root允许同根，主控制树下已登记的组件控制目录允许按原owner关系嵌套；其余具体角色目录必须分工明确。对已采用目录只验证存在、类型、身份和读取/写入权限；身份或内容缺失时停止接入。部署预检只可创建已校验的新任务工作目录；正式owner启动后的新日任务、发布generation和回测run目录继续按原协议创建。

更改路径配置意味着申请存储切换，后续必须执行所属模块的迁移/采用合同；改配置本身不移动文件、不创建空账本、不重写旧恢复证明。账本维持[私有持久化](wt-private-persistence.md)的采用和恢复规则，本轮保持已迁根，普通目录移动不能替代该协议。

首次接入步骤固定为：按已审计现址填配置→只读解析并与当前生效配置逐项比对→解决所有偏差→生成候选模块配置/CLI参数/环境变量→维护窗口沿原入口正常关闭相关owner→按原权限采用并启动→核原状态和消费者。角色路径零变化是本次首次接入的验收条件；不合格时保留原运行入口。已采用的外部C/QA/旧构建依赖继续读取原件。

恢复沿[系统恢复方案](../migration/data-storage-consolidation-plan.md#系统恢复与回退)执行。服务组范围、逻辑实例、账本水位、未决请求ID和正式报告证明保持。启动后有新业务事实时，程序回退继续使用最新状态；禁止旧库覆盖。恢复配置和历史存储采用证明分别保留，以便确认本次启动实际使用的位置。

## SPC-R5 清理与验收

每日北京时间04:00的现有Windows维护任务读取同一配置，执行旧构建清理和owner已明确退役的工作材料清理，清理前验证配置身份和当前引用。原Codex自动化已被用户删除，本次沿用现存Windows任务。仅改变work_root配置不能授权清理该目录中任意旧内容。任务正常完成时即时收尾；每日任务补收遗留。正式根、活跃任务、唯一输入、采用安装及外部恢复依赖保持保护，正式owner退役沿原合同执行。

实现与采用验收必须覆盖：

1. 使用两份隔离存储配置运行相同最小任务，产物分别进入各自指定根；源码无需改路径。缺失、错拼、相互冲突、越界或重叠配置均在业务写入前失败。
2. 以当前现址做只读映射比对：采集Writer/Reader、日线生产/消费、账本/Journal、正式CLI/观衡及各维护入口全部一致；原文件、SHA和采用身份保持。核查源码中的遗留机器路径和cwd默认写入已退出实际调用链。
3. 普通研究、测试和构建只写工作根；用户指定正式报告沿原WT完成证明进入正式根；自选、策略历史和观察数据库沿原身份读取。
4. 正常关闭、冷启动及第二次启动接续原状态；配置修改只能经原部署流程生效。改变已采用账本根或缺少证明必须被拒绝，禁止通过创建空目录掩盖错误。
5. 每日维护只处理已退役精确项；配置换根、未知文件、仍被读取材料与活动任务均触发保护；中断保留逐项执行记录。

## 已实现的工作分区与维护配置

`work` 中所有值均为相对 `work_root` 的配置路径：`development`、`tests`、`build`、`research`、`evidence`、`cache` 分别选择分区；`research_registry` 选择冻结研究输入索引文件；`retention` 选择负责人退役记录目录；`maintenance_reports` 选择日常清理报告目录。新任务通过配置取得分区后，再用主题和任务ID生成位置。修改分区配置无需修改源码。历史执行恢复可读取当时冻结的配置投影；新任务需要的字段缺失时，入口停止并报告缺失角色。

`runtime.viewer_root` 登记已采用的 WT 查看器程序与 `data.json` 工作区状态，`runtime.storage_tools` 登记维护工具安装。`maintenance.legacy_build_root` 登记旧构建清理根，`maintenance.python` 登记维护解释器。原 Windows 计划任务和操作员命令携带显式配置文件位置；解释器和日志路径作为各原入口的明确配置参数保存。旧构建根可以包含已登记查看器，除此之外具体角色保持职责分离。

每日工作区维护入口直接读取`maintenance.python`，计划任务携带配置文件位置。更换维护解释器只修改同一配置项，不在计划任务参数中重复保存第二份解释器路径。

查看器持久登记为 UTF-8，原解释器以 `-X utf8` 启动；配置入口在业务启动前验证编码模式。迁移只更新既有工作区的路径，保持ID、名称、顺序和全部报告原字节。已采用查看器及全部登记工作区在停机时也受永久清理保护。

## SPC-R6 负责人退役记录

正常收尾由任务负责人通过 `storage_retention.py retire` 明确记录可回收任务。每日 `sweep` 默认预览，`--apply` 只处理已退役且到期的记录。没有退役证明的旧目录继续保留。

| 字段 | 含义 |
|---|---|
| `schema`、`state` | 退役协议版本及明确的 `retired` 状态 |
| `source`、`work_root` | 精确任务目录和退役时工作根；换根后停止旧记录 |
| `owner`、`reason` | 负责退役的任务/人员及可丢弃依据 |
| `retired_at`、`delete_after` | 含时区的退役时间和负责人指定的最早回收时间 |
| `members` | 完整相对成员、文件/目录类型、原文件ID、修改时间、大小及文件SHA |

回收前核全部现存成员、文件身份和SHA，重查当前进程、共享输入及查看器引用。新增文件、内容变化、活跃使用或配置换根使该项受保护。每记录使用OS锁；记录与结果原子发布；部分删除按原快照的剩余子集续核。未知材料不会随目录递归清走。

研究输入登记中的文件候选、命名输入与实际导入/数据目录均由研究输入模块提供统一保护路径。任务目录包含这些路径，或位于已登记目录内部时，退役与回收均拒绝；完整成员验证后、实际删除开始前再次核对引用，覆盖退役后及验证期间新增的目录引用。`dataset:`键仅是历史位置映射，本身不授予整份旧实验永久保留资格，仍按具体输入、行情及当前使用关系保护。

实施状态与真实环境结果沿[整理方案](../migration/data-storage-consolidation-plan.md)及其执行记录登记；源码、部署、数据迁移、实际冷启动分别验收。
