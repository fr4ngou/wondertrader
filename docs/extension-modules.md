# 二次开发模块与文件

这张表适合在 PyCharm 里对照项目树看。比对起点是 WonderTrader 官方提交 `08b230dd05facf6d650d949bfe51054115a2ecb1`。下文的“新增”指该路径在这个提交中不存在，包括随系统分发的上游 wtpy 示例、测试和样本。系统各进程之间的关系见[系统设计](system-design.md)。

## 哪些目录有改动

```text
wondertrader/
├── .gitignore                         修改 · 排除本地构建产物和开发环境
├── docs/
│   ├── README.md                      修改 · 文档入口
│   ├── changelog.md                   新增 · 版本演进与修改历史
│   ├── overview.md                    新增 · 原生框架机制与二次开发全局概览
│   ├── system-design.md               新增 · 系统架构和数据来源
│   ├── extension-modules.md           新增 · 本索引
│   ├── qmt-setup.md                   新增 · 配置、构建与验证
│   └── qmt-market-collection.md       新增 · 全推采集与盘后归档
├── src/WTSUtils/WTSCfgLoader.cpp      修改 · 规避 Windows GetObject 宏与 RapidJSON 冲突
├── src/QmtAdapters/                   新增 · WT 插件、QMT 服务及管理器
│   ├── parser/、trader/、common/       C++ 行情插件、交易插件及共用类型
│   ├── sdk/、history/                  C++ 与 Python 客户端、wtpy 历史加载器
│   ├── proxy/、shm/、agent/            gRPC 服务、共享内存请求、QMT 终端调用
│   ├── manager/、distribution/        Windows 管理界面和发行包
│   └── examples/                     账户诊断示例，日常运行无需启动
├── proto/qmt/proxy/v1/                新增 · 对外 gRPC 接口与消息
├── connectors/qmt_shm/                新增 · 配对、认证及 Windows 共享内存底层
├── scripts/                           新增 · init.cmd、setup.cmd、build.cmd 和启动脚本
│   ├── project_support/windows.py     Windows 安装、构建、离线自检和启动
│   ├── guanheng_manager.py           观衡启动器、Server 和初始化命令入口
│   └── qmt_build.py                   编译适配器和打包管理器
├── apps/guanheng_manager/             新增 · 启动器、Server、系统管理和服务守护
├── apps/guanheng/                     新增 · 观衡 Web 后端与前端
├── integrations/                      新增 · 观衡所用的行情数据接口和类型
├── packages/observer-read-side/       新增 · 观衡读取策略资料和运行记录所需的包
├── strategies/                        新增 · wtpy 示例、八 ETF 策略、回测结果归档
└── tests/                             新增 · 协议、插件、引擎和管理器测试
```

`src/WtCore`、`src/WtPorter` 和 `src/WtBtPorter` 均保持 WonderTrader 基线。策略运行时加载 pip 安装的 wtpy 动态库。需要改 QMT 行情、交易或历史查询时，先看下面的扩展文件。

## 从一个功能找到源码

| 要改什么 | 从哪些文件看起 |
|---|---|
| 接收实时 Tick，处理订阅或修改字段换算 | [Parser.cpp](../src/QmtAdapters/parser/Parser.cpp) 提供 WT 插件工厂，[LiveParser.cpp](../src/QmtAdapters/parser/LiveParser.cpp) 处理 Proxy 订阅，[QuoteConversion.h](../src/QmtAdapters/parser/QuoteConversion.h) 负责行情值转换。Proxy 上多个客户端如何共享订阅见 [market.py](../src/QmtAdapters/proxy/market.py)。 |
| WT 查资金和持仓、接收回报或发单 | [Trader.cpp](../src/QmtAdapters/trader/Trader.cpp) 提供 WT 插件工厂，[LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp) 管理登录、查询和回报。[TradeProjection.h](../src/QmtAdapters/trader/TradeProjection.h) 转换账户数据，[TradeState.h](../src/QmtAdapters/trader/TradeState.h) 保存命令与回报状态。 |
| 给 WT 预加载 K 线，或处理缓存只有 20 根却要 60 根 | [wtpy_loader.py](../src/QmtAdapters/history/wtpy_loader.py) 接收 WT 回调并把 K 线交给引擎。[bars.py](../src/QmtAdapters/history/bars.py) 处理交易时钟、查询窗口、分页和完整性。 |
| 配置全推采集和收盘归档 | [collection_profile.py](../src/QmtAdapters/proxy/collection_profile.py) 定义采集权限和证券范围，[collection.py](../src/QmtAdapters/manager/collection.py) 准备 QuoteFactory 并调度盘后任务，[collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py) 核对和发布标准 DSB。部署见[全推采集文档](qmt-market-collection.md)。 |
| 修改 SDK、身份或网络连接 | [Connection.cpp](../src/QmtAdapters/sdk/Connection.cpp) 和 [WtConnection.cpp](../src/QmtAdapters/sdk/WtConnection.cpp) 是原生插件的连接入口。[python_client.py](../src/QmtAdapters/sdk/python_client.py) 提供 Python 客户端和订阅恢复。[identity.py](../src/QmtAdapters/proxy/identity.py) 在 Proxy 端核验客户端。 |
| 增加对外 RPC 或协议字段 | [proto/qmt/proxy/v1](../proto/qmt/proxy/v1/) 中有六组接口：行情 market、历史 history、基础资料 reference、账户 accounts、委托 orders 和回报 reports。共用字段放在 common.proto。修改后用 [generate.py](../src/QmtAdapters/proxy/generate.py) 生成 Python 存根，C++ 存根由 [SDK 构建](../src/QmtAdapters/sdk/CMakeLists.txt) 生成。 |
| 修改 Proxy 如何响应历史、账户或交易请求 | [qmt_proxy.py](../src/QmtAdapters/qmt_proxy.py) 是命令入口。[server.py](../src/QmtAdapters/proxy/server.py) 启动服务，[services.py](../src/QmtAdapters/proxy/services.py) 包含历史查询等处理，[trades.py](../src/QmtAdapters/proxy/trades.py) 处理交易请求和回报，[trade_route.py](../src/QmtAdapters/proxy/trade_route.py) 管理运行时「本地仿真 / 柜台直连」双账本路由隔离，[trade_mode.py](../src/QmtAdapters/proxy/trade_mode.py) 保留对旧版单账本配对的兼容。 |
| 修改本地仿真券商 | [paper.py](../src/QmtAdapters/proxy/paper.py) 管理盘口撮合、费用和账户账本，[paper_config.py](../src/QmtAdapters/proxy/paper_config.py) 校验仿真配置与运行时行情/日历边界，[paper_ledger.py](../src/QmtAdapters/proxy/paper_ledger.py) 在 Proxy 停止后归档并重置仿真账本（`trade_paper.sqlite3`）。[仿真券商回归](../tests/integration/qmt_cpp_adapters/test_paper_broker.py) 用 SDK 验证交易和恢复。 |
| 改 Proxy 到终端的通信，或改实际调用 QMT 的代码 | [shm/channel.py](../src/QmtAdapters/shm/channel.py) 调度共享内存请求，[shm/logon.py](../src/QmtAdapters/shm/logon.py) 核对 Windows 登录会话。底层通信和配对工具在 [connectors/qmt_shm](../connectors/qmt_shm/)。终端脚本从 [agent/entry.py](../src/QmtAdapters/agent/entry.py) 进入，行情转到 [market.py](../src/QmtAdapters/agent/market.py)，交易转到 [trade.py](../src/QmtAdapters/agent/trade.py)。 |
| 修改多实例管理器、Web UI、守护或安装 Agent | [qmt_manager.py](../src/QmtAdapters/qmt_manager.py) 启动多实例管理器；[manager](../src/QmtAdapters/manager/) 下 [service.py](../src/QmtAdapters/manager/service.py) 提供本地环回 HTTP API、Guardian 守护拉起与三类接入配置片段生成，[web](../src/QmtAdapters/manager/web/index.html) 提供离线双皮肤界面，[tray.py](../src/QmtAdapters/manager/tray.py) 与 [desktop.py](../src/QmtAdapters/manager/desktop.py) 提供系统托盘与 Edge `--app` 壳，[setup.py](../src/QmtAdapters/manager/setup.py) 管理多实例清单与迁移，[capabilities.py](../src/QmtAdapters/manager/capabilities.py) 组装业务静态能力，[runtime.py](../src/QmtAdapters/manager/runtime.py) 管理 Proxy 启停与路由切换，[install.py](../src/QmtAdapters/manager/install.py) 安装模型。 |
| 改 Windows 构建和发行包 | [qmt_build.py](../scripts/qmt_build.py) 是命令入口，[qmt_build_deps.py](../scripts/project_support/qmt_build_deps.py) 准备依赖，[compile-windows.ps1](../src/QmtAdapters/compile-windows.ps1) 与 [CMakeLists.txt](../src/QmtAdapters/CMakeLists.txt) 构建插件。[qmt_manager_build.py](../scripts/project_support/qmt_manager_build.py) 使用 [distribution](../src/QmtAdapters/distribution/) 下的启动文件和依赖清单生成管理器包。SDK 材料清单工具在 [qmt_sdk_manifest.py](../scripts/qmt_sdk_manifest.py)。 |
| 改观衡启动器和 Server | [win32_launcher.py](../apps/guanheng_manager/guanheng_manager/win32_launcher.py) 处理原生窗口与托盘消息。[launcher.py](../apps/guanheng_manager/guanheng_manager/launcher.py) 只守护 Server。[server.py](../apps/guanheng_manager/guanheng_manager/server.py) 组装 FastAPI 和管理接口。[guardian.py](../apps/guanheng_manager/guanheng_manager/guardian.py) 实现进程核验与重启 |
| 改系统管理或统一配置 | [系统管理工作区](../apps/guanheng/console/src/workspace/management/) 与业务页面共用观衡导航和主题。[登录入口](../apps/guanheng_manager/guanheng_manager/web/) 处理一次性票据。[configuration.py](../apps/guanheng_manager/guanheng_manager/configuration.py) 读写 `guanheng.json`，[state.py](../apps/guanheng_manager/guanheng_manager/state.py) 保存版本并生成运行文件 |
| 改观衡页面或 Web 接口 | [console/src](../apps/guanheng/console/src/) 是 React 前端，策略工作区在 [NativeStrategyWorkspace.tsx](../apps/guanheng/console/src/workspace/NativeStrategyWorkspace.tsx)。后端从 [app.py](../apps/guanheng/guanheng_app/app.py) 注册路由，[settings.py](../apps/guanheng/guanheng_app/settings.py) 读取部署配置。 |
| 查页面上某项数据的来源 | WT 运行状态见 [native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py)，券商行情见 [qmt_market.py](../apps/guanheng/guanheng_app/qmt_market.py)。同机账户由 [qmt_account_observation.py](../apps/guanheng/guanheng_app/qmt_account_observation.py) 查询。既有异机快照部署可继续使用 [account_monitor.py](../src/QmtAdapters/examples/account_monitor.py)。[integrations](../integrations/guanheng_market_client/) 包含行情与交易日历等数据类型，[observer-read-side](../packages/observer-read-side/) 供观衡解读策略和运行记录。可运行的策略示例在根目录 strategies 下。 |
| 改八 ETF 共振回测 | [strategy_v1_wtpy](../strategies/strategy_v1_wtpy/README.md) 包含策略模型、数量规划、原生 CTA 策略和日期回测入口。 |
| 改策略示例或回测归档 | [wtpy_demos](../strategies/wtpy_demos/README.md) 下 cta 和 hft 各有策略源码、参数、在线及回测入口。两个入口共用本目录的 strategy.py。[backtest_paths.py](../strategies/backtest_paths.py) 分配运行目录，[wtpy_native_results.py](../apps/guanheng/guanheng_app/wtpy_native_results.py) 直接读取原生结果；已有收据归档仍由 wtpy_archive.py 读取。 |

## 按改动选验证入口

| 改动范围 | 对应验证 |
|---|---|
| 协议、授权、订阅、历史或交易语义 | [mock QMT 接口回归](../tests/integration/qmt_cpp_adapters/mock_qmt/README.md) |
| Python 历史加载器、短缓存或回测时间边界 | [在线与回测引擎探针](../tests/integration/qmt_cpp_adapters/wtpy_native_history.py) |
| C++ 插件、Trader 就绪和回报恢复 | [插件 RPC](../tests/integration/qmt_cpp_adapters/plugin_rpc.py)、[Trader 恢复](../tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py)、[原版 CTA 联测](../tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py) |
| 启动器、Server 接管与单文件配置 | [模拟服务集成测试](../tests/integration/guanheng_manager/test_server.py) |
| 观衡读取 WT 状态或前端展示 | [观衡集成测试](../tests/integration/guanheng/)、[前端源码与同目录测试](../apps/guanheng/console/src/) |
| 管理器发行包 | [打包测试](../tests/tools/test_qmt_manager_build.py) |

## 列出完整文件清单

在仓库根目录执行下面两条命令。第一条列出相对官方基线已纳入 Git 的新增、修改和删除，第二条补上仍未加入 Git 的源码。这样在 PyCharm 审阅未提交文件时，也能看到完整范围。第二条排除了本地 IDE 设置。

```sh
git diff --name-status 08b230dd05facf6d650d949bfe51054115a2ecb1 --
git ls-files --others --exclude-standard -- . ":(exclude).idea/**"
```

观衡页面的回测提交及组合启停在 [WtRunControls.tsx](../apps/guanheng/console/src/workspace/WtRunControls.tsx)。[wt_run_control.py](../apps/guanheng/guanheng_app/wt_run_control.py) 校验本机请求、创建回测任务并返回结果身份，[backtest_worker.py](../apps/guanheng/guanheng_app/backtest_worker.py) 等待 wtpy 退出后写最终回执。[native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py) 向已登记的 WtMonSvr 组合发出启停请求。
