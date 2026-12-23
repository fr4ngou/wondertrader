# 原生 wtpy 策略通用宿主与独立启动架构（V2）

## 一、当前实现

观衡和命令行共用 [strategies.host](../../strategies/host/runner.py)。在线入口使用 `WtEngine`，历史回测使用 `WtBtEngine`。两者都按策略清单创建实例。工程采用原生 WT `08b230dd`，QMT 插件与工程构建入口位于 [src/QmtAdapters](../../src/QmtAdapters/)，运行包和工程版 wtpy 使用 ABI 12。

| 能力 | 已接入的路径 |
| --- | --- |
| 在线行情 | 业务 Proxy → `ParserQmtProxy` → 原生 CTA 或 HFT 引擎。两个引擎分别使用原生日内时钟 |
| 在线 K 线 | 共享 `history/rt` 和 `history/his`，从缓存及原生 Reader 取数。盘中缺行不请求 QMT |
| 正式回测 | 原生回放器读取本地原价 K 线或独立准备的 Tick DSB。示例可显式指定随包样本 |
| 交易 | 原生 CTA 执行器或 HFT 使用 `TraderQmtProxy`。CTA 分账模式使用 Python 分账通道 |
| 组合 | 手动信号与自动 CTA 可混合编组。通用 `allocation` 支持本地仿真和 QMT 柜台，`paper_allocation` 仅支持本地仿真 |

当前通道驱动面向沪深股票和 ETF。HFT 已支持在线盘口策略和逐笔回测。Python 可转发 L2 回调，当前 QMT 采集服务只生成分钟映射和正式 K 线。期货在线驱动、L2 行情接入与 HFT 分账属于后续扩展。详见[行情来源](qmt-raw-bars-loader.md)、[分账规则](../strategy-allocation-design.md)和[策略示例](../../strategies/wtpy_demos/README.md)。

## 二、四层通用架构总览

```mermaid
flowchart TD
    subgraph L4["L4 · 控制与观测层（CLI / WtMonSvr / 观衡 Web）"]
        CLI["命令行直跑 / 回测 CLI"]
        Web["观衡 Web & WtMonSvr"]
    end

    subgraph L1["L1 · 纯净策略包（跨市场 / 跨柜台通用）"]
        Manifest["strategy.json（引擎 / 入口类 / 默认标的 / 参数 Schema）"]
        PureStra["wtpy 策略类<br/>BaseCtaStrategy / BaseHftStrategy"]
    end

    subgraph L2["L2 · 透明宿主代理层（ManagedAdapter + GuardedContext）"]
        Adapter["ManagedCtaAdapter / ManagedHftAdapter<br/>CTA 和 HFT 回调转发 · 停机与异常处理"]
        CtxProxy["GuardedCtaContext / GuardedHftContext<br/>仅观察拦截 · 驱动级通道写门控 · 盘中闭合窗口守卫<br/>基于品种资料的多空/整手/平今校验 · 分账重定向 · 回测 ReplayTrace"]
    end

    subgraph L3["L3 · 统一运行时宿主（strategies.host）"]
        OnlineRunner["OnlineRunner（统一装配 WtEngine）<br/>参数校验 · 多品种 Basefiles · 实例排他锁<br/>驱动准入核验 · 启动持仓对账 · 恢复目录隔离 · 排空停机"]
        BacktestRunner["BacktestRunner（统一装配 WtBtEngine）<br/>正式 K 线 / Tick DSB 或演示样本<br/>品种手续费模板 · 原生结果归档发布"]
        DriverSPI["ChannelDriver 可插拔通道驱动接口"]
    end

    subgraph Drivers["底层通道驱动与 C++ 引擎插件（按柜台横向扩展）"]
        WT["WtEngine · WtDataReader"]
        BT["WtBtEngine · HisDataReplayer"]
        DSB["history/his · 正式 K 线 DSB"]
        Ticks["独立提供的 Tick DSB"]
        DMB["history/rt · 当日分钟 DMB"]
        QmtDrv["QmtProxyDriver · 沪深现货<br/>ParserQmtProxy · TraderQmtProxy"]
        ExtDrv["Future / L2 Drivers（后续扩展：期货 / 期权 / L2 现货）<br/>ParserCTP/TraderCTP · ParserXTP/TraderXTP · L2 HistorySource"]
    end

    CLI --> OnlineRunner & BacktestRunner
    Web --> OnlineRunner & BacktestRunner
    Manifest --> OnlineRunner & BacktestRunner
    PureStra --> Adapter --> CtxProxy
    OnlineRunner & BacktestRunner --> Adapter
    OnlineRunner --> DriverSPI
    DriverSPI --> QmtDrv
    DriverSPI -.-> ExtDrv
    OnlineRunner --> WT
    BacktestRunner --> BT
    DMB --> WT
    DSB --> WT & BT
    Ticks -->|HFT 回测| BT
    WT --> QmtDrv
```

---

## 三、分层详细设计

### 3.1 L1 · 纯净策略包与声明式清单（`strategy.json`）

每个策略位于 `strategies/<strategy_id>/`，标准结构仅包含两个文件：

```text
strategies/<strategy_id>/
├── strategy.json    # 策略元数据、入口类/工厂、标的约束、参数 Schema、行情与持仓策略声明
└── strategy.py      # 纯原生 BaseCtaStrategy / BaseHftStrategy 实现（可选附 3 行 run.py / runBT.py 转发脚本）
```

#### （1）策略入口

[DualThrust.py](../../strategies/wtpy_demos/cta/DualThrust.py) 用 `on_init` 准备主周期，在 `on_calculate` 读取 K 线并设置目标仓位。[HftStraDemo.py](../../strategies/wtpy_demos/hft/HftStraDemo.py) 从 Tick 读取盘口，处理委托、成交与通道回调。策略包可以用不同的模块名，以清单的 `entrypoint` 为准。

#### （2）清单与参数

[公共解析器](../../strategies/host/manifest.py)供在线、回测和观衡控制面调用。以下是 [DualThrust 现行清单](../../strategies/wtpy_demos/cta/strategy.json)的字段节选。完整参数、约束和可选值以链接文件为准。

```json
{
  "schema_version": 2,
  "id": "dual_thrust_etf",
  "engine": "cta",
  "entrypoint": "DualThrust:StraDualThrust",
  "instruments": ["SSE.ETF.510300"],
  "market_data": {
    "online": {"mode": "wt_local", "adjustment": "none", "allow_sample_data": false, "require_complete": true},
    "backtest": {"mode": "sample_csv", "allow_sample_data": true, "start": "2019-01-02", "end": "2019-01-08"}
  }
}
```

`parameters` 声明参数名、类型、默认值和适用模式。CLI 用 `--params` 提供本次覆盖，观衡按同一份清单生成表单。想验证本地 DSB 时可使用 [etf_signal_lab](../../strategies/wtpy_demos/cta_signal_lab/strategy.json)，并先准备覆盖回测和预热区间的历史。

### 3.2 L2 · 透明宿主代理层（`ManagedAdapter` + `GuardedContext`）

`WtEngine` 与 `WtBtEngine` 面向 Python `BaseCtaStrategy` / `BaseHftStrategy`（及可扩展的 `BaseSelStrategy`）分发回调。宿主在向引擎注册策略前，用 `ManagedCtaAdapter(user_strategy)` 或 `ManagedHftAdapter(user_strategy)` 包装用户策略实例，完整透传官方全量回调与 `Context` 只读方法：

- **CTA 全量回调与上下文透传**：`on_init`、`on_session_begin`、`on_session_end`、`on_calculate`、`on_calculate_done`（注：仅回测 `CtaMocker` 触发，在线 `CtaStraBaseCtx::on_schedule` 不调用此回调）、`on_tick`、`on_bar`、`on_condition_triggered`、`on_backtest_end`，以及原生 `CtaContext` 读接口。
- **HFT 全量回调与上下文透传（含 K 线复权与 Level-2 逐笔接口）**：`on_init`、`on_session_begin`、`on_session_end`、`on_tick`、`on_bar`、**`on_order_queue`（委托队列）、`on_order_detail`（逐笔委托）、`on_transaction`（逐笔成交）、`on_position`（初始持仓）**（同时保留 `on_ordque / on_orddtl / on_trans` 别名兼容）、`on_channel_ready`、`on_channel_lost`、`on_entrust`、`on_order`、`on_trade`、`on_backtest_end`；`GuardedHftContext` 对齐锁定版 `wtpy.HftContext` 标准 5 参数 `stra_buy / stra_sell` 签名，同步透传 `stra_prepare_bars` / `stra_get_bars`、`stra_get_position` 以及 **`stra_get_order_queue / stra_get_order_detail / stra_get_transaction`**（注：上游 `wtpy.HftContext` 暂未封装 L2 订阅方法，仅底层 `WtWrapper` 提供 `hft_sub_order_*`；在线模式禁用全账户盲撤 `stra_cancel_all`，要求按本实例 `localid` 逐笔 `stra_cancel`）。`GuardedCtaContext` 同步显式绑定 `wtpy.CtaContext.__alias__` 全部官方短名（如 `set_position`、`enter_long`、`sub_ticks`、`get_bars` 等）到受保护的 `stra_*` 方法，杜绝短名穿透绕过拦截。

代理层在回调与写接口边界透明完成以下横切职责：

| 拦截维度 | 拦截点 | 在线模式（`WtEngine`）行为 | 回测模式（`WtBtEngine`）行为 |
| --- | --- | --- | --- |
| 回调与停机 | CTA、HFT 回调 | 宿主跟踪正在执行的回调。HFT 在处理一条回调期间遇到新事件时，复制参数并入队，由当前执行者按序处理。该机制位于 [Python 适配器](../../strategies/host/adapters.py)，原生 Reader 和 C++ 策略不受它保护 | 按回放事件顺序执行 |
| **仅观察拦截** | CTA: `stra_set_position` / `stra_enter_*` / `stra_exit_*`<br/>HFT: `stra_buy` / `stra_sell` / `stra_cancel*` | 当部署 `enable_execution == false` 时，仅输出理论交易信号日志，**不调用底层 WT 写接口**（同时宿主置 `executers=[]` 且交易插件 `writes_enabled=false`） | 不启用拦截，正常交由 `CtaMocker` / `HftMocker` 模拟撮合 |
| **双层实盘写门控（Python 前置 + 现有 C++/Proxy 兜底）** | Python 仓位/订单写接口 + 现有 `LiveTrader::writable()` / `trades.py` | **零 C++/Proxy 改动，两层协同**：<br/>1) **Python 前置门控**：调用 `driver.allow_write(session)` 提前拦截失步或停机后的新信号，防止污染 `generated/` 目标仓位；<br/>2) **复用现有 C++ 插件与 Proxy 最终门控**：针对 CTA 已登记原生条件单（`CtaStraBaseCtx::on_tick`）或执行器定时器由 C++ 直接触发发单的路径，直接复用 [LiveTrader.cpp](../../src/QmtAdapters/trader/LiveTrader.cpp) 现有的 `writable()`（每次发单实时 `verifyRuntime()` 核对 `process_generation` / 五元组 / `writes_enabled`、自然日切核验、`reconcile()` 未决命令核销及 `!stopping_` 检查）与 [trades.py](../../src/QmtAdapters/proxy/trades.py) 现有的 `CommandKey.expected` 五元组 + `phase IN (2, 5)` 栅栏；宿主收到停机请求后排空在途回调并调用现有 `qmtStopTrader(run_id)` 即可置 `stopping_ = true` 封锁后续发单 | 不适用 |
| **主周期预热与闭合校验** | CTA 主周期 | [MainBars](../../strategies/market_data.py) 检查根数、顺序和最新闭合标签。预热不足时随 Tick 每分钟最多重读本地数据一次，未就绪不发出决策。 | 回测使用本地预热数据。 |
| **品种元数据驱动的规则保护** | 买卖与目标仓位接口 | **不硬编码市场限制、也不魔改上游 `wtpy/ProductMgr.py`**（上游 `ProductInfo` 未加载 `trademode`/`covermode`），而是由宿主统一解析 `commodities.json` 注入所有在线与回测 CTA/HFT 适配器，按各品种的 `trademode`（仅多头 `TM_Long`/`TM_LongT1` vs 多空双向 `TM_Both` vs `TM_None`）、`covermode` 与 `minlots` 执行校验：沪深现货自动拦截做空与非整手（HFT 买入/开仓严卡 `minlots` 整数倍，卖出/平仓校验有限正整数以允许 A 股零股清仓，由柜台/撮合做最终合法性校验）；期货/期权品种自动放行多空双向与 1 手粒度 | 读取同一套 `commodities.json` 注入 CTA 与 HFT 回测适配器执行相同规则，确保回测与各市场实盘行为一致 |
| **CTA 分账** | 成员持仓、可用资金和目标仓位 | 分账通道按成员记账，按标的和周期合单。实盘费用和持仓接管见[分账规则](../strategy-allocation-design.md) | 单策略回测使用 WT 模拟账户 |
| 回放记录 | `on_calculate`、`on_bar`、`on_tick`、`on_backtest_end` | 不采样 | 依据已有回调采集回放轨迹，避免额外调用取线改变订阅或回放状态 |

### 3.3 L3 · 统一运行时宿主与可插拔通道驱动（`strategies.host`）

#### （1）可插拔通道驱动抽象（`ChannelDriver`）

[ChannelDriver 与 QmtProxyDriver](../../strategies/host/drivers.py) 定义启动和运行期职责。

1. `verify_and_lock` 校验部署、连接和交易身份，可写实例取得账户锁。宿主按执行模式处理旧命令并核对目标账户。
2. `configure_engine` 配置 Parser 和交易路径。使用分账通道时，清空原生 Trader 和执行器。提供日历时调用 `prepare_live_history` 校验运行包并配置原生 Reader，在线不注册历史 Loader。
3. `allow_write` 与 `channel_state` 判断写入条件和通道状态。退出时由 `close_local_channel` 协调本地交易通道清理。

| 通道驱动 | 当前状态 | 支持市场与数据粒度 | 底层绑定组件 |
| --- | --- | --- | --- |
| **`qmt_proxy`（默认首发）** | **现有基线已齐备** | 沪深 A 股与 ETF 现货（五档 Tick、1m/5m/1d K 线与复权因子、本地仿真与实盘双账本） | `ParserQmtProxy`、`TraderQmtProxy`、`GetRuntimeInfo` 五元组核验 |
| **`ctp` / 期货驱动（规划扩展）** | 预留扩展点 | 国内商品与金融期货 / 期权（日夜盘、多空双向、平今/平昨） | WT 原生 `ParserCTP` / `TraderCTP`（或飞马/易盛等）+ 期货历史 DSB / 补数源 |
| **`xtp` / `oes` / L2 驱动（规划扩展）** | 预留扩展点 | 沪深股票 / ETF / 期权 + **Level-2 逐笔委托 / 逐笔成交 / 委托队列** | WT 原生 `ParserXTP` / `TraderXTP`（或自定义 L2 Parser）+ Tick/L2 `.dsb` 存储 |

宿主在启动时校验策略 `strategy.json` 声明的 `required_capabilities`（及订阅的品种交易所）是否被当前部署配置的 `driver` 覆盖；能力不匹配时直接给出清晰错误（例如“当前策略要求 `quote_l2` 或期货品种 `CFFEX.IF`，当前部署驱动 `qmt_proxy` 暂不支持”）。

#### （2）多市场公共基础资料与 CTA / HFT 统一行情装配

宿主在启动期调用 [native_runtime.py](../../src/QmtAdapters/native_runtime.py) 的 `check_strategy()` / `check_wheel()` 核验原生运行包与 `wtpy` Wheel ABI（`wtpy_abi_revision = 12`）。在线 `ET_CTA` 与 `ET_HFT` 共享行情目录与交易日历。

- **共享配置**。启用托管采集时，驱动使用观衡发布的 `storage_root`、交易日历和时段。未启用时可由本机部署指定。沪深在线与正式回测都需要覆盖目标日期的交易日历。
- **文件读取**。[online_store](../../strategies/market_data.py) 清除模板中的 `his_path` 并将 `data.store.path` 配到 `<storage_root>/history`。原生 Reader 读取 `rt` 和 `his`，正式回测只读历史。正式 HFT 逐笔回测需独立准备 Tick DSB。[数据源与校验](qmt-raw-bars-loader.md)
- **每日启停**。使用托管采集的进程先向 `work/strategy-readers` 登记。15:05 起观衡请求排空，采集服务在原生处理前检查退出证据，未确认时提前停止 Writer。次日可恢复的组合重新核对原身份、账户和持仓。[收盘流程](../qmt-market-collection.md#收盘归档)

#### （3）可写组账户排他锁（做法 A，零 Proxy 改动）、启动前核账与停机跨运行衔接

核心并发准则：**一个 QMT 资金账户，同一时间最多只运行一个可写策略组（或一个单独启动的可写单策略）。策略组内可以包含多个策略实例同时运行。**（只读观察运行 `enable_execution == false` 不占用账户写入名额，可与可写组或其他只读实例并行运行。）

- **组内共享**：策略组内的多个 CTA 成员注册在同一个 `WtEngine` 进程中，共用同一套交易执行配置（`WtLocalExecuter` 汇总组合目标仓位，或 `PaperChannel` 分账合单），**账户写入锁由整个策略组进程持有一次**。
- **跨组 / 单策略与组之间互斥下沉至公共宿主**：现有观衡 [strategy_groups.py](../../apps/guanheng/guanheng_app/strategy_groups.py) 的 `reserve_writer()` 仅在 Web 控制面阻止第二个可写组启动，CLI 直跑不会经过该检查。本方案**保持 QMT Proxy、Proto 与 C++ 插件原样不动**，将可写组互斥下沉到公共宿主 `OnlineRunner`：

1. **本机用户级稳定账户排他锁（做法 A：SQLite 互斥锁 + 独立原子持有者文件 + 跨入口统一）**：
   - **锁与占用信息分离**：由于 SQLite `BEGIN IMMEDIATE` 长事务持有期间，其他进程无法读取该事务内尚未提交的行（而一旦提交又会释放写锁），固定账户目录 `<user_state>/Guanheng/account-locks/<account_key>/`（Windows `%LOCALAPPDATA%`、Linux `~/.local/state`，不随 `--state-root` 或工作目录变化）采用双文件配合：
     - `lock.sqlite`：仅执行 `BEGIN IMMEDIATE` 并持有连接至进程退出清理完成，纯做内核级排他互斥（进程崩溃时由操作系统自动释放文件锁）；
     - `holder.json`：拿到 `lock.sqlite` 后立即通过临时文件 + `os.replace` 原子写入 `{run_id, group_id, strategy_id, pid, process_created, acquired_at}`。竞争失败方读取 `holder.json` 并用 `(pid, process_created)` 校验存活进程身份后提示具体占用组/运行编号；若遇极短竞态窗口尚未读到有效身份，则兜底返回明确的“账户当前正被其他可写策略占用”。
   - **稳定账户键与分账账本路径绑定**：`<account_key>` 按 `(driver, source_id, binding_id, active_trade_route)` 派生（`local_paper` 附加 `paper_ledger_generation`，**不包含**会随换证或重配对变化的 `ca_sha256` 与配对代次）。一旦某 `paper_ledger_generation` 建账启用 `paper_allocation`，同步在该账户锁目录持久化分账账本 `ledger.sqlite` 的规范绝对路径：后续启动既禁止原生 `strict` 模式写同一仿真账本代次，也在更换 `--state-root` 或原路径找不到该 `ledger.sqlite` 时**直接拒绝启动（禁止在空目录重新建账）**，因为仅凭锁目录标记无法恢复成员持仓、冻结资金与未决 `dispatch` 记录。
   - **旧写入口封禁与上线停机交接**：观衡及现有策略已全面切至 V2 宿主，旧入口 [online_runtime.py](../../strategies/online_runtime.py) `Launch.claim_account()` **直接封禁可写启动**（报错要求改用 `python -m strategies.host run`），仅保留只读观察与单测兼容，避免维护两套 `last-writer.json` 交接逻辑引入双写缺口。升级上线前须先停掉所有已运行的旧版可写进程。
   - **部署边界声明**：**CLI 与 `WtMonSvr / WatchDog` 必须使用同一个操作系统用户账号运行**（确保解析到同一份 `%LOCALAPPDATA%` / `~/.local/state` 锁目录）；同一资金账号在 QMT Proxy 中仅配置一个规范 `binding_id`，可写策略统一在同一台策略主机上托管运行，运行期不在 QMT 客户端手工并发改仓。
2. **`last-writer.json` 严格交接顺序、原身份逾期核销与零挂单准入**：
   - **命令落盘差异与交接库类型**：原生交易由 [LiveTrader.cpp](../../src/QmtAdapters/trader/LiveTrader.cpp) 先写本地 `<recovery_id>/commands.sqlite`（`pending=1`）再发 RPC；仿真分账由 [PaperChannel](../../strategies/paper_allocation.py) 将派发状态写入分账库 `ledger.sqlite`（`plans` / `dispatch` 表）。因此 `last-writer.json` 显式区分 `writer_mode`（`"strict"` 或 `"paper_allocation"`），分别记录对应的 `db_path`（`commands.sqlite` 或 `ledger.sqlite`）、`client_id`、五元组 `expected`、`group_id / strategy_id` 与 `run_id`。
   - **不可颠倒的六步启动交接顺序**（任一步失败必须**保留原 `last-writer.json` 不变**并释放锁退出）：
     `① 获取 lock.sqlite 并写 holder.json` → `② 读取旧 last-writer.json 核销上一轮未决记录，再核销本轮恢复库/分账库未决记录` → `③ 完成全账户零在挂单与持仓基线对账` → `④ 初始化/打开本轮命令库或分账库` → `⑤ 原子更新 last-writer.json 指向本轮库` → `⑥ 开放交易写入`。
   - **换客户端身份下的 `GetCommand` 核销边界**：现有 Proxy [trades.py](../../src/QmtAdapters/proxy/trades.py) 的 `GetCommand` 同时核验五元组与命令所属 `owner == principal['client_id']`，命令不存在与命令属于其他 `client_id` 均返回 `NOT_FOUND`。因此核销未决记录时：
     - 若当前客户端 `client_id` 与未决记录的原 `client_id` 不同、目标路由/五元组已变化或查询超时，**严禁将 `NOT_FOUND` 当作未派发放行**，必须保持阻断并提示使用原客户端身份核实（或人工核账）；
      - **仅当使用与原命令一致的 `client_id`（缺失或为空一律 Fail-Closed 阻断）及同一五元组身份**，先确认 Proxy 返回有效 `server_time_ms >= expires_at_ms + 2000ms`（Proxy 事务已不可能再受理该过期请求，对齐 [paper_allocation.py](../../strategies/paper_allocation.py) 逾期核销规则），**随后再二次调用 `GetCommand` 复核仍返回 `NOT_FOUND`**，才可通过显式 SQLite `BEGIN IMMEDIATE` 原子事务将该本地未决记录核销为未派发（`NOT_CALLED`）。
    - **全账户在挂委托与持仓基线核验（`position_policy`）**：`query_positions` 按「先 `ListOrders` → 再 `ListPositions` → 再复核 `ListOrders` 指纹（变动则重试）」消除在途单跨 RPC 成交盲区；鉴于现有 [WtMinImpactExeUnit.cpp](../../src/WtExeFact/WtMinImpactExeUnit.cpp) 在 `on_channel_ready()` 发现本地 `_orders_mon` 未登记的未完成挂单时会直接触发撤单，且仅凭挂单方向/数量吻合无法证明外部手工挂单归属，首版采取**零在挂单、零异常冻结资金、严查 `stradata/` 历史残留成员文件**的严格准入：

| `position_policy` | 当前状态与适用场景 | 宿主装配与启动前（全账户挂单 + 持仓）核验规则 |
| --- | --- | --- |
| **`strict`（默认）** | 可写单策略或单个可写策略组 | 获取账户锁、核销未决命令、检查全账户挂单与持仓。具体约束见 [verify_strict_baseline](../../strategies/host/drivers.py) |
| **`allocation`** | 本地仿真与 QMT 柜台的 CTA 分账 | 宿主停用原生 Trader 和执行器，核对分账账本、未结委托和持仓。首次启动实盘分账需确认柜台目标 |
| **`paper_allocation`** | 仅本地仿真 | 使用 [PaperChannel](../../strategies/paper_allocation.py) 处理分账与合单 |
| `diff` | 未开放 | 不允许多个独立策略组同时写同一账户 |

#### （4）本机部署配置（`online.local.json`）与实盘路由防呆

在线独立启动不再依赖观衡预先签发 `expected.json`，环境与驱动绑定由本机 `online.local.json` 声明（顶层保留公共宿主字段，驱动专属参数放入对应配置或兼容现有 `qmt_proxy` 扁平写法）：

```json
{
  "driver": "qmt_proxy",
  "enable_execution": false,
  "storage_root": "D:/market-data",
  "state_root": "D:/wondertrader/build/guanheng-manager",
  "client": "D:/wondertrader/build/guanheng-manager/connections/strategy/active/client.json",
  "source_id": "gjzq",
  "binding_id": "gjzq-live",
  "trade_route": "local_paper",
  "stubs": "D:/wondertrader/build/qmt-stubs",
  "sdk_library": "D:/wondertrader/build/wt-native/runtime/QmtProxySdk.dll",
  "parser_library": "D:/wondertrader/build/wt-native/runtime/ParserQmtProxy.dll",
  "trader_library": "D:/wondertrader/build/wt-native/runtime/TraderQmtProxy.dll"
}
```

在线部署按命令行 `--deployment`、策略目录的 `online.local.json`、公共 `strategies/online.local.json` 顺序查找。启用采集后共享行情目录和日历优先。CLI 回测优先使用 `--market-data-config`，未指定时可从部署文件定位本地行情与日历。

`qmt_proxy` 驱动核验业务 Proxy 的实际路由、提交状态、Agent 就绪状态、时钟偏差和当前证书权限。组内成员共用行情 Parser、Reader 和执行通道。可写组以进程为单位持有账户锁。

### 3.4 L4 · 命令行、观衡 Web 与共享状态契约

后续 Web 工作区调整、单策略自动建组与 CTA 联合回测见 [观衡策略工作区设计](../guanheng-web-design.md#策略管理在线运行与回测拟议)。本节仍描述现有启动入口。

#### （1）统一 CLI 与 `--params` 覆盖

```powershell
# 在线：单策略默认参数直接启动
.\build\wtpy\Scripts\python.exe -B -m strategies.host run dual_thrust_etf

# 在线：覆盖部分参数（兼容保留各策略目录下 python run.py --params ...）
.\build\wtpy\Scripts\python.exe -B -m strategies.host run etf_signal_lab --params .\cta-signal.params.json

# 在线：直接启动已登记在 <state_root>/groups.json 中的多实例策略组（与观衡共享同一 group_uid 恢复目录与分账库）
.\build\wtpy\Scripts\python.exe -B -m strategies.host run --group etf_combo_a

# 回测：同一策略类与同一参数契约独立执行回测
.\build\wtpy\Scripts\python.exe -B -m strategies.host backtest dual_thrust_etf `
  --start 2019-01-02 --end 2019-01-08
```

`--group <group_id>` 作为稳定策略组启动入口，与位置参数 `<strategy_id>` 互斥：兼容读取 `<state_root>/.web-control/groups.json`（观衡 Web 默认写入路径）与 `<state_root>/groups.json` 中已保存的该组 `uid`、绑定的 `strategy_id`、策略版本与成员参数列表，使 CLI 与观衡启动同一策略组时解析同一份组定义并共享完全一致的 `groups/<group_uid>/<strategy_id>` 恢复目录与分账库；对于仅含 `strategy.json + strategy.py`（无 `run.py` / `runBT.py`）的两文件 V2 策略，观衡 Web 回测与 WatchDog 在线均直接调用独立启动器 `strategies/host/launch.py`（无需额外 `PYTHONPATH`，支持 `--strategy-root` 与快照内 `strategy_root`）。单策略模式下 `--params` 同时支持**扁平参数简写**（`{"budget_fraction": 0.6}`）和**结构化覆盖**（`{"instruments": [...], "benchmarks": [...], "parameters": {...}}`），仅需填写本次修改项，其余字段由宿主与 `strategy.json` 默认值合并并执行全量校验。

#### （2）双入口共享目录与状态互通

命令行与观衡共用 `<state_root>`（默认 `<repo>/build/guanheng-manager`）下的标准文件契约：

```text
<state_root>/
├── strategy-runtime/
│   └── <instance_scope>/                 # 单策略为 <strategy_id>；组合为 groups/<group_uid>/<strategy_id>
│       ├── owner.sqlite                  # 实例级排他锁（BEGIN IMMEDIATE），CLI 与 WatchDog 互斥抢占
│       ├── current-run.json              # 当前活动/最近一次运行指针（run_id, pid, process_created, launch_source）
│       └── <recovery_id>/                # 按五元组（或分账账本）+ 证书隔离的恢复目录
│           ├── state.sqlite
│           ├── commands.sqlite
│           └── generated/
└── runs/
    └── <run_id>/
        ├── run.json                      # 宿主自建运行记录（有效参数、五元组摘要 identity_digest、启动来源）
        ├── process.json                  # 进程身份证据（run_id, pid, process_created）
        ├── status.json                   # 5 秒心跳、通道就绪状态及启动失败的结构化错误（error_code, message）
        ├── stop-request.json             # 优雅停止信号（CLI 启动与 WatchDog 启动通用）
        └── attribution/<YYYYMMDD>.json   # 委托归属导出（核对同目录 run.json）
```

1. **双入口防双开、目标固化与可写组互斥**：CLI 与观衡（经 `WtMonSvr / WatchDog`）启动同一策略实例/策略组时争抢同一把实例级 `owner.sqlite` 锁；任意两个可写单策略或可写策略组指向同一交易账户时，在对账前争抢用户级稳定账户锁（做法 A），后者立即失败并提示当前持有写入名额的 `group_id / run_id`。通过观衡页面发起启动时，前端附带 `expected_execution_mode` 与 `expected_deployment_digest`；只读状态展示允许 Proxy 离线时回退 `execution_mode="unverified"`，但 **`submit(action="start")` 与 WatchDog 登记严格 fail-closed**（Proxy 不可达或核验失败直接拒绝，绝不使用 `fallback_rec` 或本地 `declared_route` 绕过校验），后端在 WatchDog 启动快照 `.guanheng-runs/<digest>.json` 中固化 `launch_target`（含 `deployment_digest`、`execution_mode`、`recovery_id`、实时五元组 `expected` 及定时任务 `automation_only` 标记），宿主在拿账户锁前最终复核，防确认后配置漂移或切换账户。
2. **CLI 启动在观衡可见可控（含 `WtMonSvr` 离线发现与两阶段排空停机协议）**：
   - 观衡综合 WatchDog 状态与全量扫描 `discover_all_live_cli_runs()`（遍历 `strategy-runtime/*/current-run.json` 与 `strategy-runtime/groups/*/*/current-run.json`，经 `(pid, process_created)` 与 `runs/<run_id>/status.json` 核验）展示运行态，即使 `WtMonSvr` 离线也能感知存活 CLI 进程并在 Manager 退出 Drain 检查与第二可写组准入中可靠拦截（且 `WtMonSvr` 失联时绝不采纳已退出的旧 CLI `stopped` 记录伪装成已停止）。
   - **停止顺序契约（沿用 [strategy_control.py](../../apps/guanheng/guanheng_app/strategy_control.py) 现有安全机制）**：点击“停止”时，控制器**先只原子写入 `runs/<run_id>/stop-request.json`（含 `run_id` 与 `operation_id`），绝不立即调用 `stopgrp`**；宿主收到信号后先封闭 Python 新决策、等待在途决策回调结束、执行 `driver.close_local_channel()`（调用 `qmtStopTrader` 置 `stopping_ = true` 并关闭本地交易通道）、刷盘归属与 SQLite、关闭策略私有库并释放账户锁与 `owner.sqlite`（`ExitStack` 最外层顺序保障），最后在 `status.json` 写出匹配的 `stop_ready: true` 与 `stop_operation_id`。控制器**仅在确认 `stop_ready` 且复核 `process.json` 的 `(pid, process_created)` 进程身份一致后，才对 WatchDog 托管进程调用 `stopgrp`**（CLI 直跑进程在写出 `stop_ready` 后自行退出）；若等待超时则默认停留在 `unknown / stop_timeout` 不自动强杀——**仅 WatchDog 托管进程允许人工二次确认后下发 `stopgrp`，CLI 直跑进程不提供远程强杀**（由用户在终端人工核实处理）。
3. **登记与异常状态**。观衡在登记前分配运行编号。[WatchDog 登记代码](../../apps/guanheng/guanheng_app/native_wt_monitor.py)通过 `--settings .guanheng-runs/<摘要>.json` 把本次设置交给 [launch.py](../../strategies/host/launch.py)。Web 根据本次运行编号读取进程身份、状态和错误。退出前未核实的实例不能按新请求重复启动。

## 四、现有策略与验证入口

| 策略 ID | 在线行为 | 回测数据 |
| --- | --- | --- |
| [dual_thrust_etf](../../strategies/wtpy_demos/cta/strategy.json) | ETF 突破信号，可按配置使用 CTA 分账 | 随包 CSV |
| [etf_signal_lab](../../strategies/wtpy_demos/cta_signal_lab/strategy.json) | 只读的 ETF 均线或区间突破信号 | 本地原价日线 DSB |
| [hft_if](../../strategies/wtpy_demos/hft/strategy.json) | 沪深股票或 ETF 盘口与交易回报 | 随包 IF 逐笔 DSB |
| [manual](../../strategies/manual/strategy.json) | 手动信号，可与自动 CTA 混合编组 | 仅在线 |

## 五、验收重点

- [宿主与清单](../../tests/integration/guanheng/test_strategy_host_v2.py)核对 CLI 和观衡使用相同参数、交易路由与账户锁。对账不通过时保留原运行记录和未决命令。
- [采集回归](../../tests/integration/qmt_cpp_adapters/mock_qmt/test_collection.py)核对共享目录、收盘排空、未确认退出时停 Writer、正式归档与次日恢复。
- 按[原生构建与验证](../wt-native-build.md)检查 ABI、CTA 和 HFT 本地取线、原生回放，并单独验证模拟 Parser 和 Trader。

## 六、暂缓验证的原生 WT 拒单问题

以下行为来自当前使用的原生 WT `08b230dd`。QMT Proxy 链路上的实际表现待用模拟券商验证。

1. **拆单拒单的未完成量和 HFT 标签。** `TraderAdapter` 按合约维护未完成量（`undone`），收到拒单后按该合约的总量判断是否扣减。HFT 的 `buy()` 和 `sell()` 返回委托编号后才写入 `userTag`。后续分别核对拆单与异步拒单交错时的 `undone`，以及 HFT 拒单回报中的 `userTag` 是否为空。[未完成量处理](../../src/WtCore/TraderAdapter.cpp#L1479)、[HFT 下单上下文](../../src/WtCore/HftStraBaseCtx.cpp#L250)
2. **CTA 拒单早于执行器登记。** `WtMinImpactExeUnit` 在 `buy()` 或 `sell()` 返回后才向 `_orders_mon` 登记 `localid`。如果拒单先到，`undone` 即使已回滚，执行器仍可能随后把已拒订单登记成未完成订单。后续用同步屏障固定两种先后顺序，覆盖发单已返回但尚未登记的间隙，分别断言 `undone` 和 `_orders_mon` 的最终状态，并确认结果未知的委托保持未决。[拒单处理](../../src/WtExeFact/WtMinImpactExeUnit.cpp#L254)、[发单与登记](../../src/WtExeFact/WtMinImpactExeUnit.cpp#L466)
