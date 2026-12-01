# 数据整理后的恢复边界核查

类型：源码研究笔记。核对日期：2026-11-30。状态：恢复边界的只读源码依据；后续普通材料迁移已获授权并执行中，查看器及股票行情原址恢复已验真，金融完整停机恢复尚未演练。本文替代同任务前版D盘单根迁移设想；精确部署路径、进程与逐项处置清单保留在本机受控维护材料。

## 最终范围

正式行情以现有 E 盘主根为主；已采用的运行配置、CURRENT、ServiceLease、代际索引、冻结来源和安装本轮原位保留。D 盘已有正式账本、不可变日线任务/归档链及正式回测同样原位保留。通过职责登记和明确子目录用途统一管理，不为归类改名或换盘。

普通研究、开发测试和无用产物按逐项清单整理。当前运行、登录冷启动或金融恢复仍读取的外部原件，本轮明确保留为受控正式扩展依赖；只有已有数据 owner 能直接生成新描述/发布、且清单已经固定映射的非冻结材料，才按已有协议采用新位置。历史正文和 SHA 不改。

前版的全量 D/E 路径适配、跨盘 CURRENT/租约迁移、全局 Python/C++ 冻结引用重定位和再次金融迁移均撤销，本次不实施。

## 三条真实启动链分别保护

WT 七角色日常组按配置顺序启动、逆序停止；首个变更失败就保留已处理结果和 unprocessed，不自动反复启动。status 不写控制文件。依据：[group_control.py](../../apps/wt_runtime/guanheng_wt_runtime/group_control.py)，第 57–96 行。

登录自动启动组只管理四个数据角色，与日常七角色组范围不同；普通 start 沿共享 CURRENT 恢复已经采用的代。不能因 bootstrap 日期较旧就认定实际启动旧配置，也不能把自动组擅自扩为七角色而增加金融自动启动。依据：[服务控制规格](../specs/wt-service-control.md)、[service_control.py](../../apps/wt_runtime/guanheng_wt_runtime/service_control.py) 的 `_configuration_for`、`start` 和 `_start`。

只读 OS 盘点还确认两条旧 Preview 计划任务仍 Enabled/Running，并依赖独立 launcher、旧安装、SPA、观察数据、自选和报告根。它们作为活动独立实例本轮保留，不随 a154 Web 的维护被替换或删除。具体路径和 OS 状态只保存在私有清单。

## 最小恢复流程

只整理普通研究而不改变正式引用时，WT 和其它正式 owner 保持运行。实际需要维护相关 owner 的批次，先保存配置/指针摘要、进程身份、日线和分钟数据摘要、请求 UUID/slot、账本与策略水位、观察窗口和正式报告身份，再用原入口正常关闭受影响 Web、观察调度和 WT。组内逆依赖关闭由原 owner 负责。

恢复先确认原 QMT/Source/SHM 身份，沿原服务顺序启动受影响依赖，再同账恢复金融、启动受影响观察调度和 Web。保持原账户、权限、instance_id、账本、Journal、策略和命令身份；新 control_id 由原控制器生成，不重建资本基准或重发未知命令。依据：[runtime.py](../../apps/wt_runtime/guanheng_wt_runtime/runtime.py)，第 19–20、174–190、274–306 行，以及[独立运行手册](../runbooks/wt-independent-runtime.md)。

新数据描述或只读配置需要采用时走原 owner 的发布/CAS或 adopt-bootstrap；仅修改 bootstrap 后普通 start 仍会恢复原代。缺少现有协议支持的冻结原件迁移项固定原位保留，本轮不新增恢复平台。

Web 使用原 profile 的维护入口；运行期间先改 profile 会改变停止身份。观察调度从自身维护目录读取 PREPARED 并核逐级摘要，不能只保留一个 Python 文件。依据：[观衡运行手册](../runbooks/observer-runtime.md)、[市场观察维护](../runbooks/market-observation.md)、[观察 owner 模板](../../scripts/runtime_templates/observation-update-owner.py)，第 289–407 行。

## 原位保留为何足以避免新金融协议

金融恢复会读取前代配置、权限/策略来源、安装/Python证明、transition 和关闭原件，逐项核 SHA 和原业务身份。保留这些已采用 E/D 物理路径，就继续使用现有完整恢复链，无需全局字符串替换或新 Native 重定位协议。依据：[execution_recovery.py](../../apps/wt_runtime/guanheng_wt_runtime/execution_recovery.py)，第 204–456、503–624、684–722、826–891 行；[CtaProcess.cpp](../../src/GuanhengExecution/CtaProcess.cpp)，第 592–635、666–853、1005–1279 行。

当前重复迁移已经带 private_storage_origin 的金融根会被拒绝：Native storage_moved 分支要求前代没有该标记（CtaProcess.cpp 第 1035–1037 行），Python 已迁移双方要求相同来源关系（execution_recovery.py 第 810–824 行）。本次账本原位保留，不执行 prepare/adopt-private-storage，也不为目录改名开发第二次金融迁移。

现有 `_path(..., e_drive=True)` 仍限定 E，runtime_control_path 独立允许 D/E。当前最终方案保持控制根和其配置在 E，因此这项约束无需放宽。依据：[managed_local_process.py](../../apps/wt_runtime/guanheng_wt_runtime/managed_local_process.py)，第 36–50 行。

## 五条不存在的 daily-cache 属于派生缓存

服务控制器要求新 generation/daily-cache 尚不存在后才把路径写入配置（service_control.py 第 909–912 行）。兼容比较剔除 cache_root（execution_recovery.py 第 97–118 行）。Native 验原配置后为实际 Reader 改用本执行控制代独占 daily-cache，且要求它未存在（CtaProcess.cpp 第 1462–1477、1602–1604 行）。

本轮不复制或补造缺失缓存，也不把它们标为权威行情丢失。恢复核本代 Reader 实际缓存、正式发布原件与价格读回、缓存创建/复用、账本和策略状态水位；原 E 控制路径不因缓存名称迁到 D。

## 正式报告与历史安装证明

现有正式归档根本轮保留。归档读取要求普通文件且 st_nlink == 1；若有清单已决定的独立报告复制，使用普通复制，不创建硬链接或目录联接。依据：[backtest_archive.py](../../apps/guanheng/guanheng_app/backtest_archive.py)，第 93–111、383 行。

归档只核 run 内 request/result/installation 的原字节摘要，并用相对路径读取 basefiles、session-basefiles 和 outputs（同文件第 257–260、320–383 行）。旧 installation.json 内绝对程序路径是冻结历史证明，不为整理而重写；新回测使用新安装绑定。[回测手册](../runbooks/native-backtest.md) 是实际采用规则正文。

运维 STORAGE 的 observer_source_profile 属于早期采用记录，不能据此把整个旧 Web 安装误当当前运行依赖。当前 Web profile 的 environment_file 则是真实加载配置，必须单独保护。历史追溯、实际进程依赖和冷启动依赖分别标记。

## 完成与失败条件

恢复验收覆盖正式 HTTP/Reader 的日线/分钟区间、值与条数，未完请求原 ID 接续及 consumed 事实，原账本/Journal/策略水位，观察快照与已完成窗口，个人资料，以及全部正式报告。ready 只表示生命周期就绪，不能替代这些业务验证。

需要停止过的批次还要正常关闭后再次启动，并核登录四角色自动组、日常七角色组和两套独立 Preview 各自维持原范围。原位 KEEP 根的可用性同样在清理后复核，保证移走测试兄弟目录没有带走正式引用。

停止未知、文件变化或采用失败时停止该批数据变更并保留原身份。部分启动失败按逆依赖正常收口。已有新回报、命令、发布或完成窗口后，程序恢复使用最新账本/Journal/数据水位，不能用旧副本覆盖新事实。依据：[故障恢复规格](../specs/execution-fault-recovery.md)、[发布规范](../runbooks/release.md)。

本笔记记录恢复边界的源码依据。用户随后已批准实施，统一配置与原维护入口已采用，查看器停机恢复及注册报告身份验证通过；股票误分类已按原快照恢复，5337份合格DSB、342份导入收据及四股原生读取通过。金融本轮持续运行，完整停机冷启动、第二次启动和后继自然业务仍未演练，按现行owner入口及逐项实施记录验收。
