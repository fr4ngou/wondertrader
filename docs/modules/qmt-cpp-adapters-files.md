# QMT C++ 接入逐文件变更总览

这次改动让 wtpy 通过标准 WT 接口接入 QMT。实盘 Parser 和 Trader 分别提供行情与交易通道，实盘和回测 Porter 共用历史后端。它们使用 gRPC 和客户端证书访问 Proxy，终端内的 Agent 通过 Windows 命名共享内存接收请求并调用迅投接口。协议包含 6 组服务、17 个 RPC。WT 宿主按配置选择 QMT 历史后端，原生加载路径仍供其他配置使用。原八 ETF 策略核继续使用，新增 wtpy 适配器负责回调、持仓和模拟执行。

对照本地 `master`（`4021d9c8`），共 154 个文件，其中新增 129 个、修改 25 个。路径均从仓库根目录起算，含本索引。

既有 Windows 只读验收覆盖日线回放、行情首帧与退订、四项账户查询和回报流心跳。单 ETF 对照 10 个回放交易日，八 ETF 回放产生 249 行资金与 64 笔模拟成交。本轮在 macOS 和 Windows x64 分别通过 79 项 QMT 替身测试。Windows 使用 MSVC 重新构建两个宿主及插件，验证交易恢复、原生历史时点和同步、异步分钟闭合。macOS 浏览器验证了只读运维状态及模拟断线。真实 QMT 仍需用本轮版本复验。真实盘中增量、自然委托及成交回报、真实下撤单和生产吞吐仍待验收。[部署与验收手册](../runbooks/qmt-proxy-wtpy.md)

## wtpy 回测归档与原生结果核对

策略启动参数及发布时点见本索引中的 `run_archive.py`、`run_backtest.py` 和 `resonance.py`。Mac 上重新运行八 ETF 共振 1.2.2，以冻结的合成行情驱动原生回测引擎，2024-04-15 至 04-22 共调度六次。观衡页面逐日显示的权益为 1,000,000 元及随后五天的 999,940 元。逐笔表与原生输出均为 4 月 16 日 15:00 买入 510300 共 2,000 份，价格 100 元、手续费 60 元。此项验证覆盖归档与显示。

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [strategies/wtpy_backtest_archive.py](../../strategies/wtpy_backtest_archive.py) | 新增 | 为各 CTA 策略归档原生资金、成交、持仓、信号、平仓和可选决策，记录输入来源和摘要。 | 八 ETF、普通单 ETF 实际回放，归档原生文件逐字节一致。 |
| [strategies/strategy_v1_wtpy/result_archive.py](../../strategies/strategy_v1_wtpy/result_archive.py) | 新增 | 为既有八 ETF 调用方保留公共发布器的导入入口。 | 原件字节、零成交、输入中断和失败目录。 |
| [tests/integration/strategy_v1_wtpy/test_result_archive.py](../../tests/integration/strategy_v1_wtpy/test_result_archive.py) | 新增 | 覆盖发布方成功与失败路径。 | 测试以冻结原件和收据摘要为准。 |
| [apps/guanheng/guanheng_app/wtpy_archive.py](../../apps/guanheng/guanheng_app/wtpy_archive.py) | 新增 | 读取 v1/v2 回执，核对文件摘要和行数，按页读取各类原生记录与公开决策。 | 精确十进制、原生行序、分页和无成交。 |
| [apps/guanheng/guanheng_app/backtest_observation.py](../../apps/guanheng/guanheng_app/backtest_observation.py) | 修改 | 在共享归档列表分辨报告来源，按运行身份选择读取器。 | 旧归档和 wtpy 归档可并存。 |
| [apps/guanheng/guanheng_app/backtest_performance.py](../../apps/guanheng/guanheng_app/backtest_performance.py) | 修改 | 复用逐日权益预览算法。 | wtpy 权益包含已扣手续费。 |
| [apps/guanheng/guanheng_app/backtest_readonly.py](../../apps/guanheng/guanheng_app/backtest_readonly.py) | 修改 | 添加绑定收据的只读 wtpy 详情路由。 | 列表选择、分页与失效收据。 |
| [tests/integration/backtest_visuals/test_wtpy_archive_http.py](../../tests/integration/backtest_visuals/test_wtpy_archive_http.py) | 新增 | 验证归档列表和 HTTP 详情。 | 混合报告、篡改、错选、零成交与分页。 |
| [apps/guanheng/console/src/workspace/backtestApi.ts](../../apps/guanheng/console/src/workspace/backtestApi.ts) | 修改 | 识别 wtpy 的归档身份。 | 校验来源和摘要。 |
| [apps/guanheng/console/src/workspace/BacktestReportList.tsx](../../apps/guanheng/console/src/workspace/BacktestReportList.tsx) | 修改 | 在策略历史报告列表中呈现 wtpy 运行。 | 由同一回测列表进入分析。 |
| [apps/guanheng/console/src/workspace/BacktestWorkspace.tsx](../../apps/guanheng/console/src/workspace/BacktestWorkspace.tsx) | 修改 | 按所选报告打开 wtpy 或既有详情。 | 打开指定运行与切换报告。 |
| [apps/guanheng/console/src/workspace/WtpyRunDetails.tsx](../../apps/guanheng/console/src/workspace/WtpyRunDetails.tsx) | 新增 | 展示行情来源、持仓、信号、平仓与决策，区分零记录和未提供。 | 两种策略在浏览器核对明细与分页。 |
| [apps/guanheng/console/src/workspace/WtpyArchiveReport.tsx](../../apps/guanheng/console/src/workspace/WtpyArchiveReport.tsx) | 新增 | 展示人民币资金曲线、逐日原值和原生逐笔成交。 | 六个交易日与一笔模拟成交的浏览器核对。 |
| [apps/guanheng/console/src/workspace/wtpyArchiveApi.ts](../../apps/guanheng/console/src/workspace/wtpyArchiveApi.ts) | 新增 | 核对 wtpy 响应身份、日期、金额字段及成交分页。 | 运行版本与返回页绑定。 |
| [apps/guanheng/console/src/workspace/BacktestVisualChart.tsx](../../apps/guanheng/console/src/workspace/BacktestVisualChart.tsx) | 修改 | 在归档资金图上显示人民币刻度和按日查看资金。 | 窄幅波动可读。 |
| [apps/guanheng/console/src/workspace/BacktestHover.test.ts](../../apps/guanheng/console/src/workspace/BacktestHover.test.ts) | 修改 | 验证窄幅人民币权益的刻度。 | 相邻刻度可区分。 |
| [apps/guanheng/console/src/workspace/wtpyArchive.test.tsx](../../apps/guanheng/console/src/workspace/wtpyArchive.test.tsx) | 新增 | 验证 wtpy 归档列表、显示与异常分支。 | 前端回归。 |
| [docs/runbooks/runtime-operations.md](../../docs/runbooks/runtime-operations.md) | 修改 | 说明研究结果发布到观衡回测页的入口。 | 与回放启动参数和 Web 根目录一致。 |

## 接口契约

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [proto/qmt/proxy/v1/common.proto](../../proto/qmt/proxy/v1/common.proto) | 新增 | 统一 QMT 完整代码、时间范围、盘口、累计量、方向和心跳，使不同语言读取同一含义。 | 已生成 Python 与 C++ 消息，替身回归核对字段和单位。 |
| [proto/qmt/proxy/v1/market.proto](../../proto/qmt/proxy/v1/market.proto) | 新增 | 定义快照、设置订阅、流式行情和关闭订阅。客户端、订阅版本及游标用于隔离和续订。 | 双客户端替身回归。终端实测首帧、快照、退订，盘中增量待验。 |
| [proto/qmt/proxy/v1/history.proto](../../proto/qmt/proxy/v1/history.proto) | 新增 | 定义 K 线周期、复权枚举及 K 线、历史 Tick、因子的分页。K 线请求可显式允许补数。 | 替身验证缺口、补数和回读。终端实测未复权日线。 |
| [proto/qmt/proxy/v1/reference.proto](../../proto/qmt/proxy/v1/reference.proto) | 新增 | 定义证券资料与交易日查询，给调用方提供证券身份和可交易日期。 | 终端核实证券资料及回放日历。模拟终端覆盖错误市场等边界。 |
| [proto/qmt/proxy/v1/accounts.proto](../../proto/qmt/proxy/v1/accounts.proto) | 新增 | 区分资金快照、持仓、当日委托和成交，携带来源、日期及分页信息。 | 终端四项只读查询完成。替身另测空页、非空持仓及账户权限。 |
| [proto/qmt/proxy/v1/orders.proto](../../proto/qmt/proxy/v1/orders.proto) | 新增 | 定义限价下单、撤单与原命令查询，支持客户端请求重试后核查。 | 替身验证受理、幂等和结果未知。真实下单及撤单未执行。 |
| [proto/qmt/proxy/v1/reports.proto](../../proto/qmt/proxy/v1/reports.proto) | 新增 | 定义订单状态、成交、错误、心跳与回报游标。客户端可恢复已保留的回报。 | 终端收到空闲心跳。业务回报和缺口恢复由替身验证。 |

## 进程通信、终端 Agent 与配对

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [connectors/qmt_shm/agent/guanheng_qmt_shm_agent/builtin_shm.py](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/builtin_shm.py) | 修改 | 向新 Proxy 配对开放已有的认证回复环，核对业务声明、映射容量和代次。 | 原行情单槽与 16 槽、新配对单槽与多槽。 |
| [src/QmtAdapters/qmt_proxy.py](../../src/QmtAdapters/qmt_proxy.py) | 新增 | 从当前检出加载匹配版本的 Host 与 Agent 库，分派配对、服务、验收与客户端身份命令。 | Windows 经此入口启动配对和只读 Proxy。 |
| [src/QmtAdapters/shm/channel.py](../../src/QmtAdapters/shm/channel.py) | 新增 | 管理共享内存请求、截止时刻与连接代次，合并相邻快照并逐帧交付结果。区分未进入队列和已派发但结果未知。 | Windows 只读行情、账户及历史穿过真实 SHM。队列满、断线与结果未知由替身覆盖。 |
| [src/QmtAdapters/agent/entry.py](../../src/QmtAdapters/agent/entry.py) | 新增 | 在 QMT 的模型初始化、定时及停止回调里驱动 Agent，等终端就绪后读数据。 | 终端启动并提供真实数据。初始化时序有日历测试。 |
| [src/QmtAdapters/agent/market.py](../../src/QmtAdapters/agent/market.py) | 新增 | 把历史、快照、订阅、证券资料与日历请求转为 ContextInfo 等迅投调用，统一数据字段和单位。 | 终端实测资料、快照、日线与订阅首帧。周期、复权组合和增量由替身覆盖。 |
| [src/QmtAdapters/agent/trade.py](../../src/QmtAdapters/agent/trade.py) | 新增 | 核对私有账户绑定，转换资金、持仓、委托、成交及柜台回报，按权限派发命令。 | 终端四项只读查询通过。真实交易写入、盘中自然回报未验。 |
| [src/QmtAdapters/agent/account_currency.py](../../src/QmtAdapters/agent/account_currency.py) | 新增 | 验证人民币现货账户绑定，为终端资金对象币种为空时提供可追溯的备选依据。 | 真实账户四项查询通过。替身验证空值、外币和绑定不符。 |
| [src/QmtAdapters/proxy/pair.py](../../src/QmtAdapters/proxy/pair.py) | 新增 | 生成独立 SHM 身份、冻结 Agent 脚本、签发客户端证书并写出带文件摘要的配对清单。 | 既有 Windows 配对验收与本地配对启动检查。 |
| [src/QmtAdapters/proxy/identity.py](../../src/QmtAdapters/proxy/identity.py) | 新增 | 创建客户端私钥与 CSR，签发、轮换及绑定证书，支持多客户端独立认证。 | mTLS 替身验证多身份、并发登记与轮换。 |
| [src/QmtAdapters/proxy/readonly.example.json](../../src/QmtAdapters/proxy/readonly.example.json) | 新增 | 给出行情、历史的只读权限及有明确覆盖范围的沪深市场日历。 | Windows 历史回放覆盖示例日历的一部分。日历边界有离线测试。 |
| [src/QmtAdapters/proxy/account-reports.readonly.example.json](../../src/QmtAdapters/proxy/account-reports.readonly.example.json) | 新增 | 给出追加账户四项查询、回报流及资金币种绑定的配置片段。部署者填写私有账户。 | 终端实测同类绑定与只读心跳。模板中的占位值需替换。 |
| [src/QmtAdapters/proxy/requirements.txt](../../src/QmtAdapters/proxy/requirements.txt) | 新增 | 约束 Python gRPC、Protobuf、生成器和证书等运行依赖，供 Proxy 与测试环境安装。 | 部署和本机回归使用相应 Python 环境。 |

## Proxy 服务及 SDK

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [src/QmtAdapters/proxy/generate.py](../../src/QmtAdapters/proxy/generate.py) | 新增 | 从仓库的协议和标准 Protobuf 类型生成 Python 客户端与服务桩，避免两端类型漂移。 | 配对生成、模拟 RPC 与独立证书回归均使用该入口。 |
| [src/QmtAdapters/proxy/server.py](../../src/QmtAdapters/proxy/server.py) | 新增 | 校验配对清单后以客户端证书认证启动 gRPC 服务，为普通查询保留容量，并提供独立公开状态目录选项。 | 替身验证长流与普通查询并行，以及监听、链路和回报源状态分别发布。 |
| [src/QmtAdapters/proxy/manifest.py](../../src/QmtAdapters/proxy/manifest.py) | 新增 | 集中生成和核验冻结策略与生成的 Protobuf 代码摘要，保证服务进程使用完整配对。 | 配对启动及变更后拒绝启动由本地测试覆盖。 |
| [src/QmtAdapters/proxy/public_status.py](../../src/QmtAdapters/proxy/public_status.py) | 新增 | 原子发布 `CURRENT` 和同一控制代的状态，分别报告 Proxy 监听、Agent 链路、回报源和 wtpy 通道。 | 本地测试覆盖重启换代、配对目录隔离、发布失败隔离及敏感字段排除。 |
| [src/QmtAdapters/proxy/services.py](../../src/QmtAdapters/proxy/services.py) | 新增 | 实现历史与资料服务、授权及冻结分页，按请求策略在缺数时补齐并重新读取。 | 终端读取日线和资料。分页、缺口、可选补数及截止检查有替身覆盖。 |
| [src/QmtAdapters/proxy/polling.py](../../src/QmtAdapters/proxy/polling.py) | 新增 | 计算后台采集的活跃间隔、空读退避与积压续读。 | 虚拟时钟核对间隔和上限。 |
| [src/QmtAdapters/proxy/market.py](../../src/QmtAdapters/proxy/market.py) | 新增 | 按客户端和订阅 ID 维护逻辑订阅并共享源订阅，处理修订、游标、宽限和取消，拒绝已关闭的旧修订重建订阅。 | 双客户端、取消长流后重订、过期游标与关闭先到由替身覆盖。终端验证过首帧与退订。 |
| [src/QmtAdapters/proxy/trades.py](../../src/QmtAdapters/proxy/trades.py) | 新增 | 持久化命令身份与回报，分页提供账户事实，按游标发送回报，并区分明确未派发与提交结果未知。 | 终端四项只读查询及心跳有既有记录。幂等、队列满、成交回报与未知结果由替身验证。 |
| [src/QmtAdapters/proxy/history_evidence.py](../../src/QmtAdapters/proxy/history_evidence.py) | 新增 | 独立读取 QMT 日线并生成对照 CSV、来源摘要和 WT 加载窗口，供回测对账。 | Windows 同一证券独立源和回放器分别取得 14 根日线。 |
| [src/QmtAdapters/proxy/market_evidence.py](../../src/QmtAdapters/proxy/market_evidence.py) | 新增 | 分别采集证券资料、快照、订阅基线及退订结果，区分各项是否成功。 | Windows 真实终端只读验证完成。 |
| [src/QmtAdapters/proxy/account_evidence.py](../../src/QmtAdapters/proxy/account_evidence.py) | 新增 | 逐页核验四项账户查询并仅保留状态、来源日、页数及条数，便于共享结论。 | Windows 真实账户四项均完整返回。异常页及部分失败有替身测试。 |
| [src/QmtAdapters/sdk/CMakeLists.txt](../../src/QmtAdapters/sdk/CMakeLists.txt) | 新增 | 生成并汇总 C++ 消息与 gRPC stub 到共用 SDK 动态库，防止同进程重复注册描述符。 | Windows 编译并与 Porter、Parser、Trader 同进程加载。 |
| [src/QmtAdapters/sdk/Connection.h](../../src/QmtAdapters/sdk/Connection.h) | 新增 | 声明公共 mTLS 连接接口，区分普通调用截止时间和长流无进展期限。 | 经原生插件和历史探针编译、调用。 |
| [src/QmtAdapters/sdk/Connection.cpp](../../src/QmtAdapters/sdk/Connection.cpp) | 新增 | 读取证书和密钥并创建 gRPC TLS channel，让各适配器使用同一身份验证方式。 | 本机 mTLS 替身和 Windows 真实只读连接通过。 |
| [src/QmtAdapters/sdk/Export.h](../../src/QmtAdapters/sdk/Export.h) | 新增 | 为 Windows 指定生成消息的导入和导出修饰，供多个 DLL 共用同一份消息类型。 | Windows x64 SDK 和 DLL 链接、加载通过。 |
| [src/QmtAdapters/sdk/WtConnection.cpp](../../src/QmtAdapters/sdk/WtConnection.cpp) | 新增 | 从 WT 配置提取 Proxy 地址、证书、普通超时和长流无进展期限，转成通用连接参数。 | 两类原生流和历史后端使用同一配置解析，超时行为由替身覆盖。 |
| [src/QmtAdapters/sdk/python_client.py](../../src/QmtAdapters/sdk/python_client.py) | 新增 | 封装持久客户端身份、订阅意图、重新连入和主动退订，供独立 Python 策略系统使用。 | 多个客户端 mTLS 替身验证重连、游标、租约及分别退订。 |
| [src/QmtAdapters/sdk/README.md](../../src/QmtAdapters/sdk/README.md) | 新增 | 说明独立 SDK 身份、授权和订阅用法，供 WT 以外的客户端接入。 | 对应 API 由多客户端回归覆盖。文档链接已检查。 |

## 原生插件与历史后端

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [src/QmtAdapters/common/AdapterTypes.h](../../src/QmtAdapters/common/AdapterTypes.h) | 新增 | 定义 WT 引用释放方式和读取结果类型，供插件及测试后端共享对象所有权语义。 | 随原生适配器编译。回调、释放由 C++ 探针覆盖。 |
| [src/QmtAdapters/common/ClientState.h](../../src/QmtAdapters/common/ClientState.h) | 新增 | 校验和持久化客户端 UUID，使用原子发布让重启和并发启动复用同一身份。 | mTLS 插件及 Windows 只读启动使用持久客户端身份。 |
| [src/QmtAdapters/common/GrpcValues.h](../../src/QmtAdapters/common/GrpcValues.h) | 新增 | 转换沪深 WT/QMT 代码、时间和数值，统一校验进入 WT 的来源数据。 | 历史客户端、行情插件和真实快照比对覆盖常用转换。 |
| [src/QmtAdapters/common/RetainedValue.h](../../src/QmtAdapters/common/RetainedValue.h) | 新增 | 为交易投影对象提供 WT 引用语义，让异步订阅方可安全保留回调数据。 | 原生替身通过查询及订单、成交推送读取这些对象。 |
| [src/QmtAdapters/common/StreamWatchdog.h](../../src/QmtAdapters/common/StreamWatchdog.h) | 新增 | 以每帧和心跳重置无进展期限。遇到长流卡住时取消当前 RPC，使插件能回到正常的重连流程。 | mTLS 替身延迟和阻塞行情流、回报流，检查超时与恢复。 |
| [src/QmtAdapters/parser/Parser.h](../../src/QmtAdapters/parser/Parser.h) | 新增 | 声明 IParserApi 实现及可绑定的行情替身后端，把 WT 接口和行情来源分开。 | 由离线 C++ 适配器探针覆盖。 |
| [src/QmtAdapters/parser/Parser.cpp](../../src/QmtAdapters/parser/Parser.cpp) | 新增 | 导出注册及删除行情插件的 WT 工厂，按构建模式创建替身或 gRPC 实现。 | 离线动态加载和 Windows 原生 DLL 快照验收。 |
| [src/QmtAdapters/parser/LiveParser.cpp](../../src/QmtAdapters/parser/LiveParser.cpp) | 新增 | 维护 gRPC 订阅、游标和每只证券的累计量额基线，按相邻观测生成 WT Tick 增量，识别断流、重建和跨日。 | 替身覆盖首条零增量、盘中增量、跨日和退订。既有 Windows 只测首帧及退订。 |
| [src/QmtAdapters/parser/QuoteConversion.h](../../src/QmtAdapters/parser/QuoteConversion.h) | 新增 | 将 QMT 快照与历史 Tick 的时间、累计数据及各档盘口映射到 WT 结构。 | DLL 对照独立快照通过。主动篡改替身盘口时比对失败。 |
| [src/QmtAdapters/parser/ParserSmoke.cpp](../../src/QmtAdapters/parser/ParserSmoke.cpp) | 新增 | 通过实际 DLL 工厂订阅和退订证券，将回调与独立快照比对，定位转换错误。 | Windows 配对上真实只读通过。离线正反例通过。 |
| [src/QmtAdapters/trader/Trader.h](../../src/QmtAdapters/trader/Trader.h) | 新增 | 声明 ITraderApi、测试后端及串行推进回报的接口，隔离账户事实和 WT 回调。 | 离线 C++ 适配器探针覆盖。 |
| [src/QmtAdapters/trader/Trader.cpp](../../src/QmtAdapters/trader/Trader.cpp) | 新增 | 导出 WT 交易插件工厂并选择替身或真实 gRPC 后端，让宿主统一装载。 | 本机原生替身及 Windows wtpy 交易通道均装载。 |
| [src/QmtAdapters/trader/LiveTrader.cpp](../../src/QmtAdapters/trader/LiveTrader.cpp) | 新增 | 串行投递账户查询和回报，以追平心跳、授权、有效基线及未决命令核查控制写入。处理挂单归属恢复和日切。 | mTLS 替身覆盖延迟追平、挂单归属、同日和跨日基线刷新。既有 Windows 覆盖只读就绪。 |
| [src/QmtAdapters/trader/TradeOwner.h](../../src/QmtAdapters/trader/TradeOwner.h) | 新增 | 由单一工作线程排序交易操作和 SPI 回调，兼容宿主在回调内同步查询。 | 标准宿主嵌套查询、注销与停止回归通过。 |
| [src/QmtAdapters/trader/TradeProjection.h](../../src/QmtAdapters/trader/TradeProjection.h) | 新增 | 将当前总量和可卖量映射到 WT 现金持仓，保留上一日数量的原含义，并校验委托、成交及证券资料。 | 替身验证卖出范围、非空持仓、订单、成交及标签。既有真实空持仓通道通过。 |
| [src/QmtAdapters/trader/TradeState.h](../../src/QmtAdapters/trader/TradeState.h) | 新增 | 用实例私有 SQLite 保存本地委托、命令和回报进度，便于超时和重启后核查。 | 替身验证命令恢复和回报关联。真实账户写入未验。 |
| [src/QmtAdapters/history/HistoryLoader.h](../../src/QmtAdapters/history/HistoryLoader.h) | 新增 | 声明 IHisDataLoader 与可注入历史后端，供离线构建验证 WT 同步回填契约。 | C++ 离线后端探针覆盖回调与所有权。 |
| [src/QmtAdapters/history/HistoryLoader.cpp](../../src/QmtAdapters/history/HistoryLoader.cpp) | 新增 | 在调用线程用注入的历史后端回填原始或最终 K 线及复权因子。生产 Porter 使用相邻的 PorterHistory。 | C++ 替身探针验证历史数据及执行线程。 |
| [src/QmtAdapters/history/PorterHistory.h](../../src/QmtAdapters/history/PorterHistory.h) | 新增 | 定义两个 Porter 共用的历史后端接口、配置选择、冲突检查及历史 Tick 空集约定。 | 原生历史探针、Windows 回测及配置回归覆盖。 |
| [src/QmtAdapters/history/PorterHistory.cpp](../../src/QmtAdapters/history/PorterHistory.cpp) | 新增 | 通过 mTLS 分页读取 K 线、Tick 和因子，核对来源、窗口与覆盖状态，区分 Tick 成功空集和 RPC 失败。 | 本地历史 RPC 探针覆盖完整数据、空集和失败。Windows 单及八 ETF 日线回放有既有记录。 |

## WT 宿主、构建与只读观察工具

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [src/WtPorter/WtRtRunner.h](../../src/WtPorter/WtRtRunner.h) | 修改 | 在实盘 Runner 持有实例级历史路由，保证配置和后端具有相同生命周期。 | Windows WtPorter 重新编译、加载。 |
| [src/WtPorter/WtRtRunner.cpp](../../src/WtPorter/WtRtRunner.cpp) | 修改 | 在实盘 Runner 按配置选择 QMT 加载器和同目录 Reader。模块缺失、配置冲突或加载失败时阻止该实例启动。 | 本地真实 Runner 动态加载 Reader 并按时点读取。Windows 实际盘中请求待复验。 |
| [src/WtDataStorage/WtDataReader.cpp](../../src/WtDataStorage/WtDataReader.cpp) | 修改 | 仅显式构建的 ReaderQmtHistory 在整窗上按查询时点裁剪，并衔接已闭合的本地实时段。 | 原生正式 Reader 替身覆盖早于窗口、迟订证券、首根闭合分钟及日线收盘边界。 |
| [src/WtBtPorter/WtBtRunner.h](../../src/WtBtPorter/WtBtRunner.h) | 修改 | 在回测 Runner 持有 QMT 历史路由，对接已有 IBtDataLoader 注册点。 | Windows WtBtPorter 重新编译并用于两类回放。 |
| [src/WtBtPorter/WtBtRunner.cpp](../../src/WtBtPorter/WtBtRunner.cpp) | 修改 | 验证回测的生效窗口并提供 K 线、Tick 和因子。QMT Tick 来源失败后拒绝发布正常回放完成回执。 | 原生回放探针验证失败状态；既有 Windows 从空存储完成单及八 ETF 日线回测。 |
| [src/WtBtCore/HisDataReplayer.h](../../src/WtBtCore/HisDataReplayer.h) | 修改 | 声明 QMT 回放模式下的 Tick 失败结果，让宿主区分来源失败和正常结束。 | 失败状态由原生回放探针核对。 |
| [src/WtBtCore/HisDataReplayer.cpp](../../src/WtBtCore/HisDataReplayer.cpp) | 修改 | QMT 回放按模拟时刻裁剪所有证券的 K 线前缀，加载失败时清理缓存槽，区分真实 Tick、空集后的合成 Tick 及失败。 | 原生回放替身覆盖迟订证券、末笔 Tick、失败和重试。 |
| [src/WtCore/TraderAdapter.cpp](../../src/WtCore/TraderAdapter.cpp) | 修改 | 仅对 TraderQmtProxy 调整同步登录次序，并在完整基线重建时清理旧持仓、活动委托与叠加统计。 | 原生宿主替身覆盖拒绝、重复启动、旧模块、空持仓和跨日重建。 |
| [cmake/native/qmt_cpp_adapters/CMakeLists.txt](../../cmake/native/qmt_cpp_adapters/CMakeLists.txt) | 新增 | 提供仅依赖 Boost 的离线构建入口，生成可绑定替身的插件和历史探针。 | 本机独立构建并通过 CTest（1/1）。 |
| [src/QmtAdapters/CMakeLists.txt](../../src/QmtAdapters/CMakeLists.txt) | 新增 | 编排共用 SDK、生产插件、两个原生 Porter、专用 Reader、Writer 与可选验收探针。 | macOS 和 Windows x64 构建正式插件、宿主及探针。 |
| [src/QmtAdapters/writer-lifecycle.cmake](../../src/QmtAdapters/writer-lifecycle.cmake) | 新增 | 校验已登记的生命周期补丁，在构建目录重用 CORE-010 并生成显式的 WtDataStorageLifecycle。 | macOS 原生探针用独立模块完成写分钟块、重开读取及 CTA 回调。 |
| [src/QmtAdapters/WindowsRapidJson.h](../../src/QmtAdapters/WindowsRapidJson.h) | 新增 | 隔离 Windows GDI 的 GetObject 宏和 RapidJSON 同名方法，解决 MSVC 编译冲突。 | Windows WTSUtils、WtCore 编译通过。 |
| [src/QmtAdapters/compile-windows.ps1](../../src/QmtAdapters/compile-windows.ps1) | 新增 | 配置 x64 MSVC 和依赖前缀，构建产物并计算摘要，支持专用 Reader、Writer 及隔离回归探针。 | 在 Windows 通过此脚本构建全部回归目标并生成 SHA-256 清单，随后运行原生探针。 |
| [src/QmtAdapters/wtpy_windows.py](../../src/QmtAdapters/wtpy_windows.py) | 新增 | 校验并预加载 Porter 和 MSVC 运行库，再导入 wtpy；保留句柄覆盖工作线程生命周期。 | 本地替身单测核对加载顺序和句柄生命周期。既有 Windows 回放与只读通道通过。 |
| [src/QmtAdapters/examples/wtpy_channel.py](../../src/QmtAdapters/examples/wtpy_channel.py) | 新增 | 用 wtpy HFT 观察器报告交易通道就绪和失联，可发布独立的只读状态。 | 替身回调检验通道状态与进程状态分离。既有 Windows 收到就绪回调并核对资金和空持仓。 |
| [src/QmtAdapters/examples/minute_feed.py](../../src/QmtAdapters/examples/minute_feed.py) | 新增 | 写出匹配的 QuoteFactory 与 wtpy 配置，让单一 Writer 落盘分钟块并经本机 UDP 转给 CTA。 | 本地生成配置测试和真实 WT Writer、Reader、CTA 分钟闭合探针。 |
| [src/QmtAdapters/examples/report_heartbeat.py](../../src/QmtAdapters/examples/report_heartbeat.py) | 新增 | 独立打开回报流，打印心跳时间与业务帧数，用于确认空闲连接仍在运行。 | Windows 实收三次心跳。期间无业务回报。 |

## 观衡运维页

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [apps/guanheng/guanheng_app/wt_runtime_observation.py](../../apps/guanheng/guanheng_app/wt_runtime_observation.py) | 修改 | 按现有状态身份协议读取 QMT Proxy、Agent 链路、回报源和 wtpy 通道组件，限制投影字段和采样时效。 | 本地运维接口覆盖当前控制代、状态过期和字段脱敏。 |
| [apps/guanheng/guanheng_app/operations.py](../../apps/guanheng/guanheng_app/operations.py) | 修改 | 在已有运维服务组汇总 QMT 组件健康，沿用父进程的本机存活检查和组件自身发布的就绪值。 | 本地运维接口覆盖连接健康、单组件故障和恢复。 |

## wtpy 策略与回放输入

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [strategies/README.md](../../strategies/README.md) | 新增 | 汇总可运行策略、共用模型及观衡归档入口。 | 新目录下运行验收。 |
| [strategies/strategy_original/run_backtest.py](../../strategies/strategy_original/run_backtest.py)、[wtpy_replay.py](../../strategies/strategy_original/guanheng_strategy_original/wtpy_replay.py) | 新增 | 在 wtpy CTA 回调中执行冻结的原版模型，并归档原生结果。 | 固定输入与原版研究结果对照。 |
| [strategies/strategy_native/guanheng_strategy_native/wtpy_port.py](../../strategies/strategy_native/guanheng_strategy_native/wtpy_port.py) | 新增 | 为八 ETF 及原版策略提供 wtpy 资金、份额、目标和回调异常处理。 | 两策略通过同一个 CTA 适配层执行。 |
| [strategies/strategy_v1_wtpy/README.md](../../strategies/strategy_v1_wtpy/README.md) | 新增 | 记录单 ETF 回测、八 ETF 冻结归档回放和在线只读观察，补上 QuoteFactory 分钟行情和 Windows 预加载步骤。 | 既有 Windows 回放及账户通道、本机分钟闭合和策略回归。 |
| [strategies/strategy_v1_wtpy/accept_qmt_history.ps1](../../strategies/strategy_v1_wtpy/accept_qmt_history.ps1) | 新增 | 复制隔离的 wtpy 包、加载新 Porter，比对独立 QMT 历史与模拟资金、成交，方便重复验收。 | Windows 单 ETF 从空存储跑完，产生 10 行资金和 2 笔模拟成交。 |
| [strategies/strategy_v1_wtpy/callbacks.py](../../strategies/strategy_v1_wtpy/callbacks.py) | 新增 | 将 wtpy 原生回调中的异常记录并反馈给回测入口，防止调用方误报完成。 | 由单 ETF 和八 ETF 回放入口共同使用。 |
| [strategies/strategy_v1_wtpy/daily_sample.py](../../strategies/strategy_v1_wtpy/daily_sample.py) | 新增 | 规范逐日日线数据、读取对照 CSV，另提供基于合成数据的 wtpy 外部加载器。 | 策略回归验证原生缓冲和过滤，真实回放使用独立 QMT 对照。 |
| [strategies/strategy_v1_wtpy/resonance.py](../../strategies/strategy_v1_wtpy/resonance.py) | 新增 | 把原策略决策、退出和目标份额接入 wtpy CTA 的持仓、资金、时间与订单模拟，复用原策略核。 | 八 ETF 原生回放和单时点策略对照均通过。 |
| [strategies/strategy_v1_wtpy/observe.py](../../strategies/strategy_v1_wtpy/observe.py) | 新增 | 在实时 wtpy CTA 回调中核对有效输入、持仓周期与历史前缀，输出八 ETF 决策供观察。 | 策略测试覆盖过期持仓、退出恢复及重复调度。该策略盘中调度待验。 |
| [strategies/strategy_v1_wtpy/run_archive.py](../../strategies/strategy_v1_wtpy/run_archive.py) | 新增 | 使用冻结因子、辅助观测及基础资料驱动同窗口日线回放，与 Windows Porter 预加载入口衔接。 | 既有 Windows 八 ETF 每只取 250 根日线并完成全窗口回放。 |
| [strategies/strategy_v1_wtpy/run_backtest.py](../../strategies/strategy_v1_wtpy/run_backtest.py) | 新增 | 选择单 ETF 或八 ETF 回测、核验 Porter 及来源、写出结果，便于验证真实 WT 回调。 | Windows 两种策略入口均完成，资金与模拟成交文件已产生。 |
| [strategies/strategy_v1_wtpy/synthetic-days.csv](../../strategies/strategy_v1_wtpy/synthetic-days.csv) | 新增 | 提供固定的合成日线，用于隔离诊断 wtpy 回调和单位换算。 | 诊断加载器与策略回归使用该样本。 |
| [strategies/strategy_v1_wtpy/example/configbt.json](../../strategies/strategy_v1_wtpy/example/configbt.json) | 新增 | 连接 CTA 回放器与随附的基础资料、费率文件，形成默认演示配置。 | Windows 单 ETF 回测读取此示例。 |
| [strategies/strategy_v1_wtpy/example/commodities.json](../../strategies/strategy_v1_wtpy/example/commodities.json) | 新增 | 定义沪深现金 ETF 的价格精度、交易单位和 T+1 等模拟规则。 | 随示例回放加载。真实账户产品参数须单独核实。 |
| [strategies/strategy_v1_wtpy/example/contracts.json](../../strategies/strategy_v1_wtpy/example/contracts.json) | 新增 | 将示例八只 ETF 绑定到沪深交易所与 ETF 品种，供 WT 解析证券。 | 演示回放核对所用合约。八 ETF 实际验收使用归档的基础资料。 |
| [strategies/strategy_v1_wtpy/example/fees.json](../../strategies/strategy_v1_wtpy/example/fees.json) | 新增 | 提供可重复的模拟费率，用于 WT 计算演示成交费用。 | 随示例回放加载。真实账户费率未核验。 |
| [strategies/strategy_v1_wtpy/example/holidays.json](../../strategies/strategy_v1_wtpy/example/holidays.json) | 新增 | 给出演示窗口内的休市日，使 WT 能计算正确的回放交易日。 | 仅覆盖示例日期。长窗口使用对应归档日历。 |
| [strategies/strategy_v1_wtpy/example/sessions.json](../../strategies/strategy_v1_wtpy/example/sessions.json) | 新增 | 定义沪深 ETF 的上午和下午交易时段，用于构建日线与调度时点。 | 随示例回放使用。 |

## 原生及策略回归

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [tests/integration/qmt_cpp_adapters/probe.cpp](../../tests/integration/qmt_cpp_adapters/probe.cpp) | 新增 | 动态加载替身 Parser、Trader 并验证历史加载器，检查注册、线程、所有权和错误处理。 | 本机 CTest 已动态加载两个插件并验证历史后端。 |
| [tests/integration/qmt_cpp_adapters/history_client.cpp](../../tests/integration/qmt_cpp_adapters/history_client.cpp) | 新增 | 通过生产 C++ 历史后端请求 K 线、Tick 和因子，核验 WT 回调格式。 | 本机 mTLS 历史服务与实际 C++ 客户端联测通过。 |
| [tests/integration/qmt_cpp_adapters/history_rpc.py](../../tests/integration/qmt_cpp_adapters/history_rpc.py) | 新增 | 用独立 mTLS 服务返回历史页、覆盖缺口、空集及失败，让原生历史客户端可重复测试。 | 本机 mTLS 分页、K 线、Tick 和因子检查通过。 |
| [tests/integration/qmt_cpp_adapters/history_host.cpp](../../tests/integration/qmt_cpp_adapters/history_host.cpp) | 新增 | 调用真实 WT Reader、Runner 与回放器，给可确定时点的历史和 Tick 加载替身。 | 实盘和回放裁剪、分钟闭合、日线收盘、迟订证券、真实或合成 Tick、失败与重试通过。 |
| [tests/integration/qmt_cpp_adapters/minute_host.cpp](../../tests/integration/qmt_cpp_adapters/minute_host.cpp) | 新增 | 用正式 Writer 写入 Tick，经 Reader 查询并触发 CTA 分钟回调，校验成交量与分钟闭合。 | 本机原生宿主探针通过。 |
| [tests/integration/qmt_cpp_adapters/plugin_client.cpp](../../tests/integration/qmt_cpp_adapters/plugin_client.cpp) | 新增 | 加载两个真实适配器，对合成行情、账户、委托恢复、成交投影和关闭顺序断言。 | 本机原生 mTLS 替身通过，命令仅发往模拟账户。 |
| [tests/integration/qmt_cpp_adapters/plugin_rpc.py](../../tests/integration/qmt_cpp_adapters/plugin_rpc.py) | 新增 | 签发临时证书、生成桩并驱动真实动态插件，模拟丢失回复、快照不一致和长流故障，启用交易恢复测试。 | 本机原生 mTLS 回归覆盖正例和故障注入。 |
| [tests/integration/qmt_cpp_adapters/trader_host.cpp](../../tests/integration/qmt_cpp_adapters/trader_host.cpp) | 新增 | 调用 WtCore 的标准 TraderAdapter 加载真实交易插件，核验 ready、拒绝和旧模块行为。 | 本机原生宿主成功、重复启动、查询失败、模块缺失均已验证。 |
| [tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py](../../tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py) | 新增 | 在 mTLS 替身服务中模拟游标补发、挂单归属查证、日切和回报流恢复，经原生 Trader 及宿主检验。 | 本机原生回归核对恢复后的查询、委托归属和写入资格。 |
| [tests/integration/qmt_cpp_adapters/windows_av_trace.cpp](../../tests/integration/qmt_cpp_adapters/windows_av_trace.cpp) | 新增 | 在 Windows 原生访问异常时记录模块名和栈偏移，给 ctypes 故障保留定位依据。 | 供 Windows 调试使用。独立探针不覆盖所有崩溃类型。 |
| [tests/integration/qmt_cpp_adapters/test_calendar_source.py](../../tests/integration/qmt_cpp_adapters/test_calendar_source.py) | 新增 | 测试原生交易日历优先级、索引日期回退和终端初始化回调时序。 | 本机回归通过。 |
| [tests/integration/qmt_cpp_adapters/test_history_proxy.py](../../tests/integration/qmt_cpp_adapters/test_history_proxy.py) | 新增 | 验证历史缺口、允许下载后的重新读取和冻结分页，明确默认只读行为。 | 本机回归通过。真实终端自动补数未单独验收。 |
| [tests/integration/qmt_cpp_adapters/test_minute_feed.py](../../tests/integration/qmt_cpp_adapters/test_minute_feed.py) | 新增 | 生成保存在临时运行目录的两端配置，核验 Writer 和 Reader 共用存储、UDP 端口相配。 | 本机配置回归通过。 |
| [tests/integration/qmt_cpp_adapters/test_public_status.py](../../tests/integration/qmt_cpp_adapters/test_public_status.py) | 新增 | 验证状态生命周期、控制代轮换、隐私、发布失败隔离，以及真实 Proxy 服务和 HFT 回调的状态分离。 | 本机替身覆盖独立组件的就绪、断开和恢复。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/report_workload.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/report_workload.py) | 新增 | 突发注入模拟外部委托及成交，检查多读者投递、持久游标重放与命令数。 | 两条 SDK 回报流和并发资金查询。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/latency_probe.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/latency_probe.py) | 新增 | 从 SDK 压测关联 Proxy 与独立 Agent 的请求时钟，并记录锁与真实 SQLite 写事务提交。 | Windows 命名共享内存分段对照。 |
| [tests/integration/qmt_cpp_adapters/test_shm_reply_ring.py](../../tests/integration/qmt_cpp_adapters/test_shm_reply_ring.py) | 新增 | 核对配对选择、轮询间隔、布局和认证读写。 | 容量、满槽、序号、换代和帧损坏。 |
| [tests/integration/qmt_cpp_adapters/test_read_window.py](../../tests/integration/qmt_cpp_adapters/test_read_window.py) | 新增 | 验证多个资金与资料请求共享一个发送窗口。 | 取消、逐笔错误、断线与交易指令的先后顺序。 |
| [tests/integration/qmt_cpp_adapters/test_quote_window.py](../../tests/integration/qmt_cpp_adapters/test_quote_window.py) | 新增 | 核实行情积压的分批传输、回压和结束语义。 | 顺序、环满、断线、续帧与原订阅边界。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/frozen_pair_smoke.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/frozen_pair_smoke.py) | 新增 | 在目标 CPython 3.6.8 中用模拟终端执行真实配对生成的策略。 | 独立进程认证、证券资料逐项匹配、订阅回调与解订。 |
| [tests/integration/qmt_cpp_adapters/test_snapshot_queue.py](../../tests/integration/qmt_cpp_adapters/test_snapshot_queue.py) | 新增 | 验证连续快照合并、截止时刻、异常隔离和其他操作的排队次序。 | 含部分不可用回包、传输丢失、帧上限与已取消请求。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/history_workload.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/history_workload.py) | 新增 | 生成超出单帧的历史 Tick，通过 SDK 验证自动时间拆分、分页和不可再分的边界。 | 核对位置、时间、证券、成交量和冻结版本。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/shm_slots_benchmark.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/shm_slots_benchmark.py) | 新增 | 对照独立生产与消费进程在单槽、多槽、轮询和信号通知下的性能。 | 逐帧核对序号与 CRC，分别测量 4 KiB、64 KiB、2 MiB。 |
| [tests/integration/qmt_cpp_adapters/test_trade_stream.py](../../tests/integration/qmt_cpp_adapters/test_trade_stream.py) | 新增 | 验证交易回报检查点、事务回滚、跨页等待、取消、停机和追平心跳语义。 | 本机交易回报回归。 |
| [tests/integration/qmt_cpp_adapters/test_market_proxy.py](../../tests/integration/qmt_cpp_adapters/test_market_proxy.py) | 新增 | 验证来源订阅共享与客户端隔离、租约、旧修订关闭、断线游标恢复。 | 本机回归通过。 |
| [tests/integration/qmt_cpp_adapters/test_network_sdk.py](../../tests/integration/qmt_cpp_adapters/test_network_sdk.py) | 新增 | 用真实 gRPC 和证书验证多客户端隔离、身份轮换以及长流并发时普通请求可用。 | 本机回环网络回归通过。跨公网部署未单独验收。 |
| [tests/integration/qmt_cpp_adapters/test_trades.py](../../tests/integration/qmt_cpp_adapters/test_trades.py) | 新增 | 验证账户观测和币种、权限、重复命令、结果未知、回报恢复及脱敏验收输出。 | 本机替身回归通过。 |
| [tests/integration/qmt_cpp_adapters/test_wtpy_windows.py](../../tests/integration/qmt_cpp_adapters/test_wtpy_windows.py) | 新增 | 用替身 DLL 加载器核验预加载顺序以及句柄在后台线程运行期间的存活。 | 本机回归通过。Windows 实际 DLL 启动另有验收。 |
| [tests/integration/strategy_v1_wtpy/test_live_observer.py](../../tests/integration/strategy_v1_wtpy/test_live_observer.py) | 新增 | 验证当前决策、持仓周期和退出归属，以及重启恢复、行情不匹配与过期数据拒绝。 | 本机策略回归通过。 |
| [tests/integration/strategy_v1_wtpy/test_wtpy_replay.py](../../tests/integration/strategy_v1_wtpy/test_wtpy_replay.py) | 新增 | 验证可见时点、模拟持仓可卖状态、单次截止的目标一致及诊断加载器。 | 本机策略回归通过。 |
| [tests/integration/wt_observer/test_operations_service_group.py](../../tests/integration/wt_observer/test_operations_service_group.py) | 修改 | 在已有服务组回归中加入 QMT 公开状态，核对混合组件健康和权限说明独立。 | 本地运维接口覆盖采样时效、故障影响范围、恢复及敏感字段排除。 |

## 跨平台模拟终端与性能测量

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [tests/integration/qmt_cpp_adapters/mock_qmt/README.md](../../tests/integration/qmt_cpp_adapters/mock_qmt/README.md) | 新增 | 给出离线验收及性能复测命令，记录各负载吞吐、尾延迟、游标失效和模拟边界。 | 文中全套发现命令在本机运行通过。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/__init__.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/__init__.py) | 新增 | 将模拟目录标记为 Python 测试包，使 unittest 能从上级目录递归发现其用例。 | 本机递归发现并执行本目录 6 项功能测试。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/local_proxy.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/local_proxy.py) | 新增 | 使用正式 Proxy 的服务入口、临时证书和随机端口，仅替换下游终端传输。 | 真实回环 mTLS 经过此处完成 6 项接口测试。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/mock_terminal.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/mock_terminal.py) | 新增 | 在独立线程模拟 ContextInfo、下撤单与回报，加载实际 Agent 以验证终端边界。 | 本机模拟成交、部分成交撤单、重复回报过滤等用例通过。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/test_contract.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/test_contract.py) | 新增 | 按协议枚举各 RPC 的请求叶字段，对照证券、历史、订阅、账户、委托和回报场景。 | 本机 6 项测试通过，含双客户端、模拟盘中增量和幂等。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/cadence_workload.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/cadence_workload.py) | 新增 | 在行情与回报 SDK 订阅同时在线时定时注入行情或外部交易回报。 | 空闲首条、持续行情与回报 P95、空闲 CPU，对照已提交回报游标。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/benchmark.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/benchmark.py) | 新增 | 测量单笔/批量快照、行情增量及并发账户查询时的交付延迟与吞吐，校验实际送达数量。 | macOS 16 只证券每只 100 次/秒时收齐 3,200 条。旧版 64 只高压测试触发 OUT_OF_RANGE，新版在对照负载交付全部 20,480 条。生产吞吐待验。 |
| [tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py](../../tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py) | 新增 | 在 Windows 上使用命名共享内存连接模拟 Agent，测量包括进程间传输的完整往返。 | Windows 四组跨进程负载通过，两组均收齐 384 条增量；混合负载确认资金查询和回报心跳。 |

## 规范、操作手册与变更索引

| 仓库路径 | 状态 | 改动及原因 | 验证范围 |
|---|---|---|---|
| [docs/architecture/README.md](../../docs/architecture/README.md) | 修改 | 在架构决策索引加入 QMT Proxy SDK，便于查找组件边界与多客户端决策。 | 文档导航检查。 |
| [docs/architecture/adr/0037-qmt-proxy-sdk.md](../../docs/architecture/adr/0037-qmt-proxy-sdk.md) | 新增 | 记录选择 gRPC、Protobuf、Proxy、SHM 与 Agent 分层的理由，以及跨客户端的身份与权限边界。 | 协议与实现可交叉核对。运行证据见部署手册。 |
| [docs/maintenance/upstream-overrides.md](../../docs/maintenance/upstream-overrides.md) | 修改 | 登记两个 Porter、Reader、回放器、交易通道的配置分流及退出条件，补充现有 CORE-010 Writer 的独立构建入口。 | 对应上游变更有原生宿主、分钟写入及历史回放验证。 |
| [docs/modules/observer-platform.md](../../docs/modules/observer-platform.md) | 修改 | 记录 QMT 四类组件如何接入现有只读运维服务组、各自状态含义和样本时效。 | 与公开状态发布和运维 API 替身相互核对。 |
| [docs/runbooks/qmt-proxy-wtpy.md](../../docs/runbooks/qmt-proxy-wtpy.md) | 新增 | 列出配对、构建和安装、wtpy 启动、只读验证、运维状态接入及查看回测结果的步骤。 | 既有 Windows 只读验收、本轮双平台替身、浏览器页面及文档路径核对。 |
| [docs/specs/README.md](../../docs/specs/README.md) | 修改 | 将 QMT C++ 接入规格接入仓库现有规格索引。 | 文档导航检查。 |
| [docs/specs/qmt-cpp-adapters.md](../../docs/specs/qmt-cpp-adapters.md) | 新增 | 约定 WT 接口、RPC 迅投映射、分钟数据路径、交易恢复规则和实时及回测历史可见窗口。 | 本机接口回归及真实终端的部分能力已验，逐项边界见上表。 |
| [docs/modules/qmt-cpp-adapters-files.md](../../docs/modules/qmt-cpp-adapters-files.md) | 新增 | 按仓库路径索引本分支的改动、用途与验证范围，便于逐文件评审。 | 与 master 以来的全部差异及本次新增文件、相对链接逐项比对。 |

## Windows Proxy 管理器增量

| 入口或目录 | 职责 |
|---|---|
| [管理器入口](../../src/QmtAdapters/qmt_manager.py)及 [manager](../../src/QmtAdapters/manager/) | `desktop.py` 提供本机向导及状态页，`setup.py` 采集 SDK 与登记实例，`install.py` 核验、备份并安装 Agent 模型，`network.py` 保存地址与服务端证书，`runtime.py` 管理进程，`autostart.py` 管理当前用户的登录快捷方式。 |
| [Proxy](../../src/QmtAdapters/proxy/)及 [SHM](../../src/QmtAdapters/shm/) | `pair.py`、`channel.py`、`logon.py` 对新配对绑定登录用户和活动会话；`server.py` 接进程收据；`identity.py` 承担证书登记和授权审计；`activity.py`、`services.py`、`market.py`、`trades.py` 和 `public_status.py` 提供活动采样及有限的公开汇总。 |
| [构建入口](../../scripts/project.py)、[发行构建器](../../scripts/project_support/qmt_manager_build.py)及 [发行原件](../../src/QmtAdapters/distribution/) | 生成 Windows x64 离线 ZIP，提供启动脚本、依赖锁、许可证及启动自检。 |
| [观衡状态读取](../../apps/guanheng/guanheng_app/wt_runtime_observation.py)及 [运维工作区](../../apps/guanheng/console/src/workspace/OperationsWorkspace.tsx) | 将当前进程的活动流总数和最近业务成功时间投影到系统状态页。 |
| [适配器集成测试](../../tests/integration/qmt_cpp_adapters/)及 [构建测试](../../tests/tools/test_qmt_manager_build.py) | 覆盖安装冲突、进程代际、授权、离线包和 Windows 受管实例。 |
