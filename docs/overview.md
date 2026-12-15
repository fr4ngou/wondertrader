# 观衡与 WonderTrader 系统架构全局概览

本文作为工程总览入口，先概述 WonderTrader 原生内核与运行机制，再梳理围绕 QMT 跨环境接入、全市场行情采集、观衡 Web 管控与策略执行的整体架构和五大核心模块，便于快速建立全局认知并跳转至各专题文档。

## 一、WonderTrader 原生框架核心机制

WonderTrader 是以 **C++ 为高性能内核、Python（`wtpy`）为应用层外延** 的全市场量化交易开发框架，核心机制围绕分层引擎、信号与执行分离以及插件化数据伺服展开。

### 1. 分层与四大策略引擎

- **内核与应用分层**：`src/WtCore`、`src/WtPorter` 与 `src/WtBtPorter` 负责行情分发、内存切片缓存、净仓位合并、执行拆单与风控；应用层通过 `wtpy` 调用同一套 C++ 核心驱动在线引擎（`WtEngine`）与统一回测引擎（`WtBtEngine`）。
- **四大策略引擎定位**：
  - **CTA（同步事件 + 时间驱动）**：面向标的较少、计算较快的择时或中低频策略，策略通过上下文回调获取缓存 K 线并表达目标仓位。
  - **SEL（异步定时截面驱动）**：面向数千只股票的多因子选股或大计算量截面调仓，按日内、每日、每周等调度周期异步触发重算。
  - **HFT（微秒级事件驱动）**：面向低延时高频策略，直接响应逐笔/盘口 Tick 并通过绑定交易通道自主管理委托与撤单。
  - **UFT（极速策略引擎）**：从 `WtCore` 剥离、全部在 C++ 内实现，面向超低延时（百纳秒级）交易场景。

### 2. M+1+N 信号与执行分离

- **理论部位与净头寸合并**：同一组合盘下，多个策略各自维护独立的理论部位并单独核算绩效；引擎汇总各策略信号形成组合净目标头寸，避免同一标的内部自成交并降低保证金与手续费占用。
- **执行器与多账户并发**：目标头寸确定后交由后台执行器（Executer）拆单，再经一个或多个交易通道（`ITraderApi`）按各自资金倍率与风控参数并发执行。
- **离合器与多层风控**：支持组合虚拟资金风控、通道流量合规风控、账户资金回撤风控以及“离合器”机制——断开信号执行但不中断策略计算，便于风险发生时继续观测理论表现。

### 3. 标准扩展边界与本地数据伺服

- **柜台与数据源解耦**：通过动态库接口 `IParserApi`（实时行情）与 `ITraderApi`（委托、成交、资金与持仓）对接不同柜台；外部历史 K 线可通过 `set_extended_data_loader` 回调注入引擎。
- **本地存储与分发**：`QuoteFactory` 连接 Parser，通过 `WtDataStorage` 将盘中实时行情写入 `mmap` 映射文件（`.dmb`）并广播给多个组合盘，收盘后归档为高压缩二进制历史文件（`.dsb`）。
- **监控与守护**：`wtpy` 内置 `WtMonSvr`（含 WatchDog 进程守护），负责策略组启停、状态登记与事件推送。

## 二、架构设计原则与全局拓扑

系统整体遵循 **“C++ 高性能内核与外部接入、观测控制面解耦”** 的架构原则：`src/WtCore`、`src/WtPorter` 和 `src/WtBtPorter` 专注于引擎计算与回放，策略进程直接加载 `wtpy` 原生动态库；所有券商终端桥接、双账本仿真/柜台路由、全市场行情归档及 Web 监控控制面均通过标准插件接口与独立受管服务分层构建。

```mermaid
flowchart TB
    subgraph qmtHost["QMT 所在 Windows 终端机"]
        QMT["QMT 终端行情与柜台"]
        AgentBiz["业务 Agent (Python 3.6)"]
        AgentCol["采集 Agent (Python 3.6)"]
        ShmBiz["业务共享内存"]
        ShmCol["采集共享内存"]
        ProxyBiz["业务 QMT Proxy (gRPC / mTLS / 本地仿真)"]
        ProxyCol["采集 QMT Proxy (gRPC / mTLS)"]
        QMT <--> AgentBiz
        QMT <--> AgentCol
        AgentBiz <--> ShmBiz <--> ProxyBiz
        AgentCol <--> ShmCol <--> ProxyCol
    end

    subgraph wtHost["策略与监控运行环境 (Windows / Linux x64)"]
        WT["wtpy 在线或回测引擎 (ParserQmtProxy / TraderQmtProxy / 历史加载器)"]
        MonSvr["WtMonSvr (WatchDog)"]
        Launcher["观衡启动器"] -->|守护| GH["Guanheng Server"]
        Browser["观衡 Web · 业务与系统管理"] <--> GH
        GH -->|托管| Obs["市场观察采集"]
        GH -->|托管| Schedule["行情采集调度"]
        Schedule --> QF["QuoteFactory + WtDataStorage"]
        Schedule --> DsbPub["收盘核对补数与 DSB 发布"]
        ProxyCol -->|全推| QF
        ProxyCol -->|历史核对| DsbPub
        BTDir["build/backtests 原生 CSV 归档"]
        WT <-->|"gRPC / mTLS"| ProxyBiz
        MonSvr -->|WatchDog 启停在线策略| WT
        WT --> BTDir
        ProxyBiz -->|"行情、K 线及只读账户查询"| GH
        GH <-->|托管监控、策略组控制与状态| MonSvr
        BTDir -->|"资金曲线与成交"| GH
    end
```

## 三、系统五大核心板块

### 1. QMT 跨环境 / 跨机器接入链路（Agent ↔ SHM ↔ Proxy ↔ WT 插件）

为打通仅支持 Windows 桌面端及内置 Python 3.6 的 QMT 终端与跨平台 WT 策略进程，工程在 [src/QmtAdapters/](../src/QmtAdapters) 与 [connectors/qmt_shm/](../connectors/qmt_shm) 构建了四层桥接体系：

- **终端内 Agent 与共享内存通道**：在 QMT「模型研究」中运行的 [entry.py](../src/QmtAdapters/agent/entry.py)（含行情 [market.py](../src/QmtAdapters/agent/market.py) 与交易 [trade.py](../src/QmtAdapters/agent/trade.py)），通过 [connectors/qmt_shm/](../connectors/qmt_shm) 及 [channel.py](../src/QmtAdapters/shm/channel.py)、[logon.py](../src/QmtAdapters/shm/logon.py) 建立带 Windows 登录会话核验与配对鉴权的共享内存通道。
- **QMT Proxy 网关（Python 3.12）**：[qmt_proxy.py](../src/QmtAdapters/qmt_proxy.py) 与 [server.py](../src/QmtAdapters/proxy/server.py) 暴露 [proto/qmt/proxy/v1/](../proto/qmt/proxy/v1) 定义的六组 mTLS gRPC 接口（`market`、`history`、`reference`、`accounts`、`orders`、`reports`）：
  - **多客户端治理与安全**：[identity.py](../src/QmtAdapters/proxy/identity.py) 按客户端证书核验身份、账户绑定与证书级 `writes_enabled` 写授权（新签发默认只读）；[market.py](../src/QmtAdapters/proxy/market.py) 汇总多客户端自选证券或全推市场（`SH`/`SZ`）订阅；[trades.py](../src/QmtAdapters/proxy/trades.py) 校验五元组交易身份、四项基线对账与证书写权限。
  - **智能历史补数与批量列式传输**：[services.py](../src/QmtAdapters/proxy/services.py) 提供单标的 `QueryBars`（按客户端权限缺口补数回读）与多标的 `QueryBarsBatch`（批量读取终端缓存），SHM 采用 `columns + bars` 列式回包，对外 `Bar.time` 统一使用 Unix 秒。
  - **双账本路由与本地仿真券商**：[trade_route.py](../src/QmtAdapters/proxy/trade_route.py)、[account_ledger.py](../src/QmtAdapters/account_ledger.py)、[paper.py](../src/QmtAdapters/proxy/paper.py)、[paper_config.py](../src/QmtAdapters/proxy/paper_config.py) 与 [paper_ledger.py](../src/QmtAdapters/proxy/paper_ledger.py) 支持业务网关在 `local_paper`（`trade_paper.sqlite3`）与 `qmt_counter`（`trade_qmt.sqlite3`）之间运行时切换；本地仿真复用真实 QMT 实时盘口做沪深主板 A 股 / ETF 限价撮合（整数厘记账、T+1/T+0 批次、资金与份额冻结、累计佣金及印花税），并可配合 [account_allocation.py](../strategies/account_allocation.py) 与 [paper_allocation.py](../strategies/paper_allocation.py) 实现多 CTA 策略资金与持仓分账。
- **WT 原生插件与历史加载器**：
  - **C++ SDK 与插件**：[Connection.cpp](../src/QmtAdapters/sdk/Connection.cpp) 提供 `QmtProxySdk`；[LiveParser.cpp](../src/QmtAdapters/parser/LiveParser.cpp) 实现 `ParserQmtProxy`（支持按代码表与 `full_market` 按市场动态全推）；[LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp) 实现 `TraderQmtProxy`，本地维护 SQLite 命令去重、五元组身份绑定与回报游标，遇到回报断档、路由代次变化或跨交易日主动退出就绪状态以防重复累计持仓。
  - **历史与复权加载器**：正式策略默认通过 `wt_local` 读取本地盘中 `.dmb` 与归档 `.dsb`，八 ETF 由 [native_history.py](../strategies/strategy_v1_wtpy/native_history.py) 基于盘前同步的 WT 累计复权因子（`factors/adjfactors.json`）提供 `-` 后缀前复权日线；[wtpy_loader.py](../src/QmtAdapters/history/wtpy_loader.py) 与 [bars.py](../src/QmtAdapters/history/bars.py) 同时提供直查 Proxy 的区间查询、批量拉取与完整窗口校验能力。
- **多实例 QMT Proxy 管理器与自动化打包**：[qmt_manager.py](../src/QmtAdapters/qmt_manager.py) 通过本地环回 HTTP 服务（[service.py](../src/QmtAdapters/manager/service.py) + 离线 [Web UI](../src/QmtAdapters/manager/web/index.html)）与 Win32 系统托盘 / Edge `--app`（[tray.py](../src/QmtAdapters/manager/tray.py)、[desktop.py](../src/QmtAdapters/manager/desktop.py)）统一纳管多个业务主通道（双账本路由切换、仿真账本重置、原地更新配对）和只读全推行情网关，内置 Guardian 崩溃自动拉起与客户端证书读写权限/别名治理；[qmt_build.py](../scripts/qmt_build.py) 负责准备依赖、编译插件及生成离线运行包。

### 2. 独立全市场行情采集与盘后 DSB 归档通道

为防止全市场行情订阅冲击实盘交易链路，前置机使用独立的只读全推 QMT 模型与全推 Proxy 进程隔离流量，观衡宿主由 `Guanheng Server` 统一托管 `QuoteFactory` 与归档调度（详见 [全推采集与盘后归档](qmt-market-collection.md)）：

- **盘前清单与复权因子、盘中落盘**：[guanheng_manager/collection.py](../apps/guanheng_manager/guanheng_manager/collection.py) 在交易日 `08:00` 通过 `ListInstruments` 冻结当日沪深股票与 ETF 清单并增量同步复权因子，`09:00` 以 OS 级单 Writer 进程保护启动原生 `QuoteFactory` + `WtDataStorage` 接收全市场增量并写入 `.dmb` 映射文件。
- **收盘核对、自动补跑与手工区间补数**：[collection_profile.py](../src/QmtAdapters/proxy/collection_profile.py)、[collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py) 与 [archive_range.py](../apps/guanheng_manager/guanheng_manager/archive_range.py) 在收盘后逐标的核对连续竞价闭合 K 线（排除集合竞价 Bar），对缺口优先走 `QueryBarsBatch` 批查并按需单查补数，经 `WtDtHelper` 原生回读校验后原子发布 `.dsb`；支持单日最多 3 次自动补跑以及基于 `history/.coverage` 摘要校验的手工跨日区间补数。

### 3. 「观衡（Guanheng）」Web 监控、投研与行情终端

日常运行 `scripts\start-guanheng.cmd`。桌面启动器只守护 Guanheng Server。基础服务的设置和启停在「观衡 Web → 系统管理」。[操作手册](../apps/guanheng_manager/README.md)列出了单文件配置与停机顺序。

观衡在 [apps/guanheng/](../apps/guanheng) 下提供生命周期独立于策略进程的 Web 服务（FastAPI 后端 [app.py](../apps/guanheng/guanheng_app/app.py) + React/TS 前端 [App.tsx](../apps/guanheng/console/src/App.tsx)），并由 [guanheng_market_client](../integrations/guanheng_market_client) 与 [observer-read-side](../packages/observer-read-side) 提供行情与策略数据解读能力：

- **策略组观测、组合调度与回测控制**：[native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py)、[strategy_control.py](../apps/guanheng/guanheng_app/strategy_control.py) 与 [strategy_groups.py](../apps/guanheng/guanheng_app/strategy_groups.py) 对接 `WtMonSvr` 管理组合定义、启动预检、幂等启停、定时调度与运行心跳/成交归属；[backtest_jobs.py](../apps/guanheng/guanheng_app/backtest_jobs.py) 与 [wt_run_control.py](../apps/guanheng/guanheng_app/wt_run_control.py) 支持从页面发起隔离回测、实时回放采样及报告归档整理。
- **只读账户查询**：[qmt_account_observation.py](../apps/guanheng/guanheng_app/qmt_account_observation.py) 复用行情连接，按需向业务 Proxy 查询资金、持仓、委托与成交。策略停机后仍可查询。页面分别展示账户成交与策略自身发布的成交。
- **原生回测直读**：[wtpy_native_results.py](../apps/guanheng/guanheng_app/wtpy_native_results.py) 直接扫描 `build/backtests/<策略名>/<运行编号>/` 下 `WtBtEngine` 产出的原始 CSV（依据表头自动区分 CTA 与 HFT），呈现资金曲线与逐笔明细。
- **证券行情、自选与市场观察**：配套 [build_security_catalog.py](../scripts/build_security_catalog.py) 生成带拼音的沪深股票/ETF/指数本地搜索目录，支持自选股维护、经 [qmt_market.py](../apps/guanheng/guanheng_app/qmt_market.py) 直连 Proxy 的分时及多交易日滚轮缩放 K 线图表，以及独立采集运行的市场观察指标看板（`guanheng-observation`）。

### 4. 清单化策略体系与「八 ETF 共振」原生迁移

工程在 `strategies/` 下通过 `strategy.json` 统一描述策略模式、入口脚本、参数模型与标的，使命令行脚本与观衡页面共用同一份清单：

- **八 ETF 共振策略**：[strategy_v1_wtpy](../strategies/strategy_v1_wtpy/README.md) 将核心信号与份额规划（`guanheng_strategy_v1` / `guanheng_strategy_core` / `guanheng_strategy_native`）迁移至原生 `wtpy` CTA 引擎，使用沪深双市场对齐日历及本地原价 DSB / 等比前复权（`-` 后缀，基于盘前同步因子）双日线窗口求值，支持离线日期回测、在线实盘/仿真调仓以及本地仿真分账模式。
- **标准化 `wtpy` 示例**：[wtpy_demos](../strategies/wtpy_demos/README.md) 改造上游 CTA（510300 五分钟 DualThrust、ETF 均线与区间突破只读组合）与 HFT 盘口示例，实现受管在线运行与离线回测共用同一份 `strategy.py`，其中 DualThrust 支持单成员及多实例本地仿真分账。

### 5. 离线替身（Mock）与全链路集成验收体系

围绕协议契约、C++ 插件、历史加载、本地仿真与全推采集，[tests/](../tests) 下建立了分层回归与验收入口：

- **Mock 协议与授权回归**：[mock_qmt](../tests/integration/qmt_cpp_adapters/mock_qmt/README.md) 覆盖订阅租约、并发重试、历史缺口补数与交易写入授权等核心契约。
- **C++ 插件与引擎探针**：[plugin_rpc.py](../tests/integration/qmt_cpp_adapters/plugin_rpc.py) 与 [trader_recovery_rpc.py](../tests/integration/qmt_cpp_adapters/trader_recovery_rpc.py) 验证原生 DLL/SO 的 RPC 行为与回报断档恢复；[wtpy_cta_trader.py](../tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py) 在原版 CTA 进程内联测 Parser、Trader 与历史加载器；[wtpy_native_history.py](../tests/integration/qmt_cpp_adapters/wtpy_native_history.py) 校验 `wtpy` 内外短缓存边界。
- **仿真撮合与采集验收**：[test_paper_broker.py](../tests/integration/qmt_cpp_adapters/test_paper_broker.py) 验证本地仿真下单、撮合与重启恢复；[windows_collection.py](../tests/integration/qmt_cpp_adapters/windows_collection.py) 验收 Windows 全推采集与原生 DSB 回读；[观衡集成测试](../tests/integration/guanheng) 与前端同目录单测保障 Web 端行为。

## 四、专题文档导航

| 想深入了解什么 | 阅读入口 |
| --- | --- |
| 策略、QMT Proxy、历史加载与观衡之间的数据流与边界 | [系统设计](system-design.md) |
| 工程目录结构、功能源码定位与对应验证入口 | [系统模块与源码索引](extension-modules.md) |
| 构建插件、安装 QMT Agent、本地仿真券商、配置观衡与运行回归 | [部署与验证](qmt-setup.md) |
| 独立全推采集通道、QuoteFactory 落盘与收盘 DSB 归档 | [全推采集与盘后归档](qmt-market-collection.md) |
| 八 ETF 共振、CTA / HFT 策略示例与本地仿真分账设计 | [策略分账设计](strategy-allocation-design.md) · [八 ETF 共振](../strategies/strategy_v1_wtpy/README.md) · [wtpy 策略示例](../strategies/wtpy_demos/README.md) |
