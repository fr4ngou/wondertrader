# 系统模块与源码索引

这张表适合在 IDE 里对照项目树快速定位代码。系统各进程之间的数据流与职责边界见[系统设计](system-design.md)。

## 核心目录结构

```text
wondertrader/
├── docs/
│   ├── README.md                      文档总入口
│   ├── development-and-review.md      开发、发布与代码评审规范（10 项必查清单）
│   ├── changelog.md                   架构演进与修改历史
│   ├── wt-native-build.md             原生构建、升级与 ABI 验收
│   ├── overview.md                    原生内核机制与系统全局概览
│   ├── system-design.md               系统架构和数据来源
│   ├── strategy-allocation-design.md  CTA 分账（本地仿真和 QMT 柜台）
│   ├── guanheng-manager-design.md     观衡启动器与 Guanheng Server 设计（附评审记录）
│   ├── guanheng-web-design.md         观衡 Web 客户端与服务端设计（附评审记录）
│   ├── guanheng-joint-delivery.md     启动器、Server 与 Web 联合交付记录
│   ├── extension-modules.md           本索引
│   ├── specs/                         行情来源、策略宿主和 QMT 性能
│   ├── qmt-setup.md                   配置、构建与验证
│   └── qmt-market-collection.md       全推采集、复权因子与盘后/区间归档
├── src/WtCore/、WtPorter/、WtBtPorter/ WonderTrader C++ 实时与回测核心引擎
├── src/WtDataStorage/、QuoteFactory/   原生实时行情映射（.dmb）与历史压缩存储（.dsb）
├── src/QmtAdapters/                   WT 插件、QMT 网关服务、公共账本及多实例管理器
│   ├── account_ledger.py              仿真券商与策略分账共用的整数厘现货账本
│   ├── parser/、trader/、common/       C++ 行情插件、交易插件及共用类型
│   ├── native/                        工程原生构建入口与依赖清单
│   ├── sdk/、history/                  客户端、历史查询、因子同步和独立回测 Loader
│   ├── proxy/、shm/、agent/            gRPC 服务、共享内存请求、QMT 终端调用
│   ├── manager/、distribution/        QMT Proxy 多实例管理界面和离线发行包
│   └── examples/                     账户离线诊断示例，日常运行无需启动
├── proto/qmt/proxy/v1/                对外 gRPC 服务与消息协议定义
├── connectors/qmt_shm/                配对渲染、会话认证及 Windows 共享内存底层传输
├── scripts/                           init.cmd、setup.cmd、build.cmd 和启动脚本
│   ├── project_support/windows.py     Windows 安装、构建、离线自检和启动
│   ├── guanheng_manager.py           观衡启动器、Server 和初始化命令入口
│   └── qmt_build.py                   编译适配器和打包 QMT Proxy 管理器
├── apps/guanheng_manager/             观衡启动器、Server、系统管理和基础服务守护
├── apps/guanheng/                     观衡 Web 后端（FastAPI）与前端（React）
├── integrations/                      观衡所用的行情数据接口和类型
├── packages/observer-read-side/       观衡读取策略资料和运行记录所需的只读包
├── strategies/                        策略、分账协调器与行情配置
│   ├── host/                          观衡与 CLI 共用的在线、回测宿主
│   └── market_data.py                 共享目录、读者登记与本地行情校验
└── tests/                             协议、插件、引擎、分账和管理器集成测试
```

策略运行时直接加载 `wtpy` 动态库。需要修改 QMT 行情、交易、历史查询或观衡管控时，可按下面的功能索引定位源码。

`strategy_job.py`、`strategy_replay_facts.py` 和 `thread_owner.py` 以 `apps/guanheng/guanheng_app/` 为维护源。修改时同步更新 `packages/observer-read-side/wt_runtime/guanheng_wt_runtime/` 下的同名只读包副本。

## 从一个功能找到源码

| 要改什么 | 从哪些文件看起 |
|---|---|
| 接收实时 Tick，处理订阅或修改字段换算 | [LiveParser.cpp](../src/QmtAdapters/parser/LiveParser.cpp) 提供 WT 插件工厂，处理 Proxy 订阅，[QuoteConversion.h](../src/QmtAdapters/parser/QuoteConversion.h) 负责行情值转换。Proxy 上多个客户端如何共享订阅见 [market.py](../src/QmtAdapters/proxy/market.py)。 |
| WT 查资金和持仓、接收回报或发单 | [LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp) 提供 WT 插件工厂，管理登录、查询和回报。[TradeProjection.h](../src/QmtAdapters/trader/TradeProjection.h) 转换账户数据，[TradeState.h](../src/QmtAdapters/trader/TradeState.h) 保存命令与回报状态。 |
| 在线 CTA / HFT 和正式回测 | [runner.py](../strategies/host/runner.py) 调用 [market_data.py](../strategies/market_data.py) 生成共享路径。原生 [WtDataReader](../src/WtDataStorage/WtDataReader.cpp) 读取 DSB 和 DMB，[HisDataReplayer](../src/WtBtCore/HisDataReplayer.cpp) 读取历史。独立研究可显式使用 [QmtHistoryLoader](../src/QmtAdapters/history/wtpy_loader.py) |
| 行情采集表单与 Writer 实际参数 | [表单](../apps/guanheng/console/src/workspace/management/ManagementForms.tsx) → [配置校验](../apps/guanheng_manager/guanheng_manager/configuration.py) → [采集服务](../apps/guanheng_manager/guanheng_manager/collection.py) 生成 `dtcfg.json`。原生 [WtDataWriter](../src/WtDataStorage/WtDataWriter.cpp) 写分钟 DMB，观衡单独发布 K 线 DSB |
| 配置全推采集、复权因子和盘后/区间归档 | [collection_profile.py](../src/QmtAdapters/proxy/collection_profile.py) 定义采集权限和证券范围，[guanheng_manager/collection.py](../apps/guanheng_manager/guanheng_manager/collection.py) 与 [writer.py](../apps/guanheng_manager/guanheng_manager/writer.py) 冻结按日清单、同步盘前复权因子（[factors.py](../src/QmtAdapters/history/factors.py)）、守护单实例 QuoteFactory 并调度盘后归档，[archive_range.py](../apps/guanheng_manager/guanheng_manager/archive_range.py) 执行手工跨日区间补数，[collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py) 核对并发布标准 DSB。部署见[全推采集文档](qmt-market-collection.md)。 |
| 修改 SDK、身份或网络连接 | [Connection.cpp](../src/QmtAdapters/sdk/Connection.cpp) 和 [WtConnection.cpp](../src/QmtAdapters/sdk/WtConnection.cpp) 是原生插件的连接入口。[python_client.py](../src/QmtAdapters/sdk/python_client.py) 提供 Python 客户端和订阅恢复。[identity.py](../src/QmtAdapters/proxy/identity.py) 在 Proxy 端核验客户端。 |
| 增加对外 RPC 或协议字段 | [proto/qmt/proxy/v1](../proto/qmt/proxy/v1/) 中有六组接口：行情 market、历史 history、基础资料 reference、账户 accounts、委托 orders 和回报 reports。共用字段放在 common.proto。修改后用 [generate.py](../src/QmtAdapters/proxy/generate.py) 生成 Python 存根，C++ 存根由 [SDK 构建](../src/QmtAdapters/sdk/CMakeLists.txt) 生成。 |
| 修改 Proxy 如何响应历史、账户或交易请求 | [qmt_proxy.py](../src/QmtAdapters/qmt_proxy.py) 是命令入口。[server.py](../src/QmtAdapters/proxy/server.py) 启动服务，[services.py](../src/QmtAdapters/proxy/services.py) 包含运行信息、证券目录和单/批量历史查询等处理，[trades.py](../src/QmtAdapters/proxy/trades.py) 处理交易请求和回报，[trade_route.py](../src/QmtAdapters/proxy/trade_route.py) 管理运行时「本地仿真 / 柜台直连」双账本路由隔离。 |
| 修改本地仿真券商或策略分账 | [account_ledger.py](../src/QmtAdapters/account_ledger.py) 定义共用的整数厘现货账本、FIFO 持仓批次与累计计费；[paper.py](../src/QmtAdapters/proxy/paper.py) 管理盘口撮合和仿真账户账本，[paper_config.py](../src/QmtAdapters/proxy/paper_config.py) 校验仿真配置与运行时行情/日历边界，[paper_ledger.py](../src/QmtAdapters/proxy/paper_ledger.py) 在 Proxy 停止后归档并重置仿真账本（`trade_paper.sqlite3`）；[account_allocation.py](../strategies/account_allocation.py) 与 [paper_allocation.py](../strategies/paper_allocation.py) 实现单策略及多 CTA 成员分账、存量持仓接管与未结委托恢复。[分账与仿真回归](../tests/integration/qmt_cpp_adapters/test_strategy_allocation.py) 及 [test_paper_broker.py](../tests/integration/qmt_cpp_adapters/test_paper_broker.py) 验证账本、合单与恢复。 |
| 改 Proxy 到终端的通信，或改实际调用 QMT 的代码 | [shm/channel.py](../src/QmtAdapters/shm/channel.py) 调度共享内存请求，[shm/logon.py](../src/QmtAdapters/shm/logon.py) 核对 Windows 登录会话。底层通信和配对工具在 [connectors/qmt_shm](../connectors/qmt_shm/)。终端脚本从 [agent/entry.py](../src/QmtAdapters/agent/entry.py) 进入，行情转到 [market.py](../src/QmtAdapters/agent/market.py)，交易转到 [trade.py](../src/QmtAdapters/agent/trade.py)。 |
| 修改多实例管理器、Web UI、守护或安装 Agent | [qmt_manager.py](../src/QmtAdapters/qmt_manager.py) 启动多实例管理器；[manager](../src/QmtAdapters/manager/) 下 [service.py](../src/QmtAdapters/manager/service.py) 提供本地环回 HTTP API、Guardian 守护拉起与三类接入配置片段生成，[web](../src/QmtAdapters/manager/web/index.html) 提供离线双皮肤界面，[tray.py](../src/QmtAdapters/manager/tray.py) 与 [desktop.py](../src/QmtAdapters/manager/desktop.py) 提供系统托盘与 Edge `--app` 壳，[setup.py](../src/QmtAdapters/manager/setup.py) 管理多实例清单与迁移，[capabilities.py](../src/QmtAdapters/manager/capabilities.py) 组装业务静态能力，[runtime.py](../src/QmtAdapters/manager/runtime.py) 管理 Proxy 启停与路由切换，[install.py](../src/QmtAdapters/manager/install.py) 安装模型。 |
| 改 Windows 构建和发行包 | [qmt_build.py](../scripts/qmt_build.py) 是命令入口，[qmt_build_deps.py](../scripts/project_support/qmt_build_deps.py) 准备依赖，[compile-windows.ps1](../src/QmtAdapters/compile-windows.ps1) 与 [CMakeLists.txt](../src/QmtAdapters/CMakeLists.txt) 构建插件。[qmt_manager_build.py](../scripts/project_support/qmt_manager_build.py) 使用 [distribution](../src/QmtAdapters/distribution/) 下的启动文件和依赖清单生成管理器包。SDK 材料清单工具在 [qmt_sdk_manifest.py](../scripts/qmt_sdk_manifest.py)。 |
| 改观衡启动器和 Server | [win32_launcher.py](../apps/guanheng_manager/guanheng_manager/win32_launcher.py) 处理原生窗口与托盘消息。[launcher.py](../apps/guanheng_manager/guanheng_manager/launcher.py) 只守护 Server。[server.py](../apps/guanheng_manager/guanheng_manager/server.py) 组装 FastAPI 和管理接口。[guardian.py](../apps/guanheng_manager/guanheng_manager/guardian.py) 实现进程核验与重启 |
| 改系统管理或统一配置 | [系统管理工作区](../apps/guanheng/console/src/workspace/management/) 与业务页面共用观衡导航和主题。[登录入口](../apps/guanheng_manager/guanheng_manager/web/) 处理一次性票据。[configuration.py](../apps/guanheng_manager/guanheng_manager/configuration.py) 读写 `guanheng.json`，[state.py](../apps/guanheng_manager/guanheng_manager/state.py) 保存版本并生成运行文件 |
| 改观衡页面、策略控制或回测作业 | [console/src](../apps/guanheng/console/src/) 是 React 前端，策略工作区在 [NativeStrategyWorkspace.tsx](../apps/guanheng/console/src/workspace/NativeStrategyWorkspace.tsx)，组合管理在 [StrategyGroups.tsx](../apps/guanheng/console/src/workspace/StrategyGroups.tsx)。后端从 [app.py](../apps/guanheng/guanheng_app/app.py) 注册路由，[strategy_control.py](../apps/guanheng/guanheng_app/strategy_control.py) 与 [strategy_groups.py](../apps/guanheng/guanheng_app/strategy_groups.py) 处理启动预览、分账预检、幂等启停与组合调度，[backtest_jobs.py](../apps/guanheng/guanheng_app/backtest_jobs.py) 管理回测作业、进度采样与归档整理，[settings.py](../apps/guanheng/guanheng_app/settings.py) 读取部署配置。 |
| 查页面上某项数据的来源 | WT 运行状态见 [native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py)，券商行情见 [qmt_market.py](../apps/guanheng/guanheng_app/qmt_market.py)。同机账户由 [qmt_account_observation.py](../apps/guanheng/guanheng_app/qmt_account_observation.py) 查询。既有异机快照部署可继续使用 [account_monitor.py](../src/QmtAdapters/examples/account_monitor.py)。[integrations](../integrations/guanheng_market_client/) 包含行情与交易日历等数据类型，[observer-read-side](../packages/observer-read-side/) 供观衡解读策略和运行记录。可运行的策略示例在根目录 strategies 下。 |
| 改策略示例或回测归档 | [wtpy_demos](../strategies/wtpy_demos/README.md) 下 cta 和 hft 各有策略源码、参数、在线及回测入口。两个入口按清单的 `entrypoint` 创建策略实例。[backtest_paths.py](../strategies/backtest_paths.py) 分配运行目录，[wtpy_native_results.py](../apps/guanheng/guanheng_app/wtpy_native_results.py) 直接读取原生结果；已有收据归档仍由 wtpy_archive.py 读取。 |

## 按改动选验证入口

| 改动范围 | 对应验证 |
|---|---|
| 协议、授权、订阅、历史或交易语义 | [mock QMT 接口回归](../tests/integration/qmt_cpp_adapters/mock_qmt/README.md) |
| 共享目录、启动与回测 | [采集与归档测试](../tests/integration/qmt_cpp_adapters/mock_qmt/test_collection.py)、[在线历史](../tests/integration/qmt_cpp_adapters/wtpy_local_history.py) 和[原生回测](../tests/integration/qmt_cpp_adapters/wtpy_bt_range_history.py)（仅回测脚本加 `--native`） |
| C++ 插件、Trader 就绪和回报恢复 | [插件 RPC](../tests/integration/qmt_cpp_adapters/plugin_rpc.py)、[Trader 恢复](../tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py)、[原版 CTA 联测](../tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py) |
| 启动器、Server 接管与单文件配置 | [模拟服务集成测试](../tests/integration/guanheng_manager/test_server.py) |
| 观衡读取 WT 状态或前端展示 | [观衡集成测试](../tests/integration/guanheng/)、[前端源码与同目录测试](../apps/guanheng/console/src/) |
| 管理器发行包 | [打包测试](../tests/tools/test_qmt_manager_build.py) |

## 常用改动与控制流入口

策略管理、在线与回测共享 [StrategyLaunch.tsx](../apps/guanheng/console/src/workspace/StrategyLaunch.tsx) 和 [strategy_manifest.py](../apps/guanheng/guanheng_app/strategy_manifest.py)；[strategy_groups.py](../apps/guanheng/guanheng_app/strategy_groups.py) 管理自动组身份与槽位。联合 CTA 的正式 DSB 时钟与成员上下文在 [joint_backtest.py](../strategies/host/joint_backtest.py)，资金、冲突和分配在 [joint_execution.py](../strategies/host/joint_execution.py)，报告由 [wtpy_native_results.py](../apps/guanheng/guanheng_app/wtpy_native_results.py) 读取。验证入口：[页面交互](../apps/guanheng/console/src/workspace/StrategyLaunch.test.tsx)、[登记与快照](../tests/integration/guanheng/test_managed_run_control.py)、[原生回放和对账](../tests/integration/qmt_cpp_adapters/test_joint_backtest.py)。

观衡页面的回测提交及组合启停在 [WtRunControls.tsx](../apps/guanheng/console/src/workspace/WtRunControls.tsx)。[wt_run_control.py](../apps/guanheng/guanheng_app/wt_run_control.py) 组装控制路由，[strategy_control.py](../apps/guanheng/guanheng_app/strategy_control.py) 与 [策略宿主驱动](../strategies/host/drivers.py) 完成预检、身份绑定与幂等启停，[backtest_jobs.py](../apps/guanheng/guanheng_app/backtest_jobs.py) 与 [backtest_worker.py](../apps/guanheng/guanheng_app/backtest_worker.py) 管理回测进程树并在退出后写最终回执，[native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py) 向已登记的 WtMonSvr 组合发出启停请求。
