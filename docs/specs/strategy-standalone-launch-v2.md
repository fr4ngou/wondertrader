# 原生 wtpy 策略通用宿主与独立启动架构（V2）

状态 **已落地（V2 通用多市场可扩展版）**。本文以仓库现有的 **`WtEngine`、`WtBtEngine`、区间历史 Reader（`WtRangeReader` / `RangeBars`）及已落地的 QMT 插件** 为首发基线，定义一套**与具体券商通道、交易市场解耦**、完整支持**零侵入原生 `wtpy` 策略**的通用宿主架构。相关现有设计见[系统设计](../system-design.md)、[观衡启动器与 Guanheng Server](../guanheng-manager-design.md)、[观衡 Web 客户端与服务端设计](../guanheng-web-design.md)与[策略资金与持仓分账设计](../strategy-allocation-design.md)。

---

## 一、设计目标与现状诊断

### 1.1 现有基线（保留并复用）

仓库底层已完成 WonderTrader C++ 内核与 QMT 通道的深度适配，**本方案不改动以下底层基线**：

- **在线与回测引擎**：`WtEngine`（`ET_CTA` / `ET_HFT`，共用 [WtDaySessionTicker.h](../../src/WtCore/WtDaySessionTicker.h) 跨日 `rollover` 时钟、`.dmb` 收盘解映射与 [WtDtMgr.h](../../src/WtCore/WtDtMgr.h) 数据锁保护下的连续切片拷贝）与 `WtBtEngine`（`CtaMocker` / `HftMocker`，支持 `minfee` 最低手续费模板），由 [native_runtime.py](../../src/QmtAdapters/native_runtime.py)（`wtpy_abi_revision >= 7`）统一校验原生运行包与 `wtpy` Wheel ABI 一致性。
- **CTA / HFT 统一的 C++ 区间历史与复权合并**：在线 [WtRangeReader.cpp](../../src/WtDataStorage/WtRangeReader.cpp) 与回测 [RangeBars.cpp](../../src/WtBtCore/RangeBars.cpp) 已能在 CTA 与 HFT 的 `stra_prepare_bars` / `stra_get_bars` 底层自动按交易日历合并本地 `work/market`（`.dmb`）、`history/his`（`.dsb`）、复权因子（含在线串行回调 `stra_reload_adjustment_factors`）与 Python [QmtHistoryLoader](../../src/QmtAdapters/history/wtpy_loader.py) 区间补数。
- **QMT 实时与交易安全插件**：`ParserQmtProxy` 提供实时 Tick；`TraderQmtProxy`（[LiveTrader.cpp](../../src/QmtAdapters/trader/LiveTrader.cpp)）在 C++ 层强制执行交易身份五元组核验、四项账户基线对账、幂等命令库 `commands.sqlite`、`run_id` 委托归属以及 `qmtChannelState` / `qmtStopTrader` 状态与排空控制。

### 1.2 现状症结

当前策略层未能实现“标准 `wtpy` 策略即插即用”，根源在于**宿主职责反向侵入了策略业务代码，且引擎装配按策略重复实现**：

1. **横切胶水侵入策略类**：[DualThrust.py](../../strategies/wtpy_demos/cta/DualThrust.py)、[HftStraDemo.py](../../strategies/wtpy_demos/hft/HftStraDemo.py) 与 [cta_signal_lab/strategy.py](../../strategies/wtpy_demos/cta_signal_lab/strategy.py) 内部混杂了 `self.heartbeat.*`、`self.observe_only`、`MainBars`、`self.replay` 与 `self.allocation` 分支。
2. **启动器重复且绑定预检产物**：[strategy_v1_wtpy/run.py](../../strategies/strategy_v1_wtpy/run.py)、[qmt_online.py](../../strategies/wtpy_demos/qmt_online.py) 及各策略 `runBT.py` 各自拼装 `wt.json`、拷贝插件 DLL、切换目录，且在线启动强依赖观衡两阶段预检预先生成的 `expected.json`，无法从命令行直接运行。

### 1.3 V2 核心目标

1. **策略 100% 原生纯净与全特性兼容**：完整兼容 `wtpy` 标准策略模型（`BaseCtaStrategy`、`BaseHftStrategy`，并预留 `BaseSelStrategy` 扩展位），透传包括五档 Tick、K 线、条件单以及 **HFT Level-2 逐笔委托/逐笔成交/委托队列（`on_orddtl` / `on_trans` / `on_ordque`）** 在内的全部原生回调与 `Context` API；**同一份策略类不经修改即可运行于回测、仿真与实盘**。
2. **市场规则与柜台通道可插拔（不把 A 股 / QMT 写死在架构层）**：多空方向、T+0 / T+1、平今/平昨（`covermode`）、最小交易单位（`minlots`）与夜盘时段统一由 WonderTrader 原生品种与时段资料（`commodities.json` / `sessions.json`）驱动；底层行情与交易柜台抽象为可插拔的 **`ChannelDriver`（通道驱动）**——当前首发内置 `qmt_proxy`（沪深股票/ETF），后续扩展期货（如 CTP）、L2 极速柜台（如 XTP / OES）或其他券商时，策略层、代理层与观衡控制面零架构改动。
3. **非侵入式宿主代理**：心跳监控、只读观察拦截、交易通道写门控、盘中闭合 K 线窗口守卫、品种交易规则校验、本地仿真分账桥接与回测图表 `ReplayTrace` 录制，全部下沉到宿主透明代理层。
4. **统一宿主与双入口互通**：由统一的 `strategies.host` 提供在线与回测运行器；命令行（默认参数或 `--params` 覆盖）与观衡页面调用同一入口，共享实例排他锁、状态目录与恢复目录，消除 `expected.json` 与两阶段预检耦合。

---

## 二、四层通用架构总览

```mermaid
flowchart TD
    subgraph L4["L4 · 控制与观测层（CLI / WtMonSvr / 观衡 Web）"]
        CLI["命令行直跑 / 回测 CLI"]
        Web["观衡 Web & WtMonSvr"]
    end

    subgraph L1["L1 · 纯净策略包（跨市场 / 跨柜台通用）"]
        Manifest["strategy.json（引擎 / 入口类 / 默认标的 / 参数 Schema）"]
        PureStra["纯原生 wtpy 策略类<br/>BaseCtaStrategy / BaseHftStrategy (/ BaseSelStrategy)<br/>（支持股票 · ETF · 期货 · 期权 · Tick & L2 逐笔回调）"]
    end

    subgraph L2["L2 · 透明宿主代理层（ManagedAdapter + GuardedContext）"]
        Adapter["ManagedCtaAdapter / ManagedHftAdapter<br/>全量官方回调转发 · 回调互斥锁 · 异常捕获传播"]
        CtxProxy["GuardedCtaContext / GuardedHftContext<br/>仅观察拦截 · 驱动级通道写门控 · 盘中闭合窗口守卫<br/>基于品种资料的多空/整手/平今校验 · 分账重定向 · 回测 ReplayTrace"]
    end

    subgraph L3["L3 · 统一运行时宿主（strategies.host）"]
        OnlineRunner["OnlineRunner（统一装配 WtEngine）<br/>参数校验 · 多品种 Basefiles · 实例排他锁<br/>驱动准入核验 · 启动持仓对账 · 恢复目录隔离 · 排空停机"]
        BacktestRunner["BacktestRunner（统一装配 WtBtEngine）<br/>K 线 / Tick / L2 逐笔回放 · 复权因子 · 扩展历史补缺<br/>品种手续费模板 · 原生结果归档发布"]
        DriverSPI["ChannelDriver 可插拔通道驱动接口"]
    end

    subgraph Drivers["底层通道驱动与 C++ 引擎插件（按柜台横向扩展）"]
        WT["WtEngine / WtBtEngine · WtDataStorage (WtRangeReader / RangeBars)"]
        QmtDrv["QmtProxyDriver（当前已实现：沪深现货）<br/>ParserQmtProxy · TraderQmtProxy · QmtHistoryLoader"]
        ExtDrv["Future / L2 Drivers（后续扩展：期货 / 期权 / L2 现货）<br/>ParserCTP/TraderCTP · ParserXTP/TraderXTP · L2 HistorySource"]
    end

    CLI --> OnlineRunner & BacktestRunner
    Web --> OnlineRunner & BacktestRunner
    Manifest --> OnlineRunner & BacktestRunner
    PureStra --> Adapter --> CtxProxy
    OnlineRunner & BacktestRunner --> Adapter
    OnlineRunner --> DriverSPI
    DriverSPI --> QmtDrv & ExtDrv
    OnlineRunner & BacktestRunner --> WT
    WT --> QmtDrv & ExtDrv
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

#### （1）纯净策略代码示例

策略类通过标准构造函数接收 `name`、标的与 `strategy.json` 声明的参数（或提供 `create_strategy(spec)` 工厂函数），内部无任何框架私有对象：

```python
from wtpy import BaseCtaStrategy, CtaContext


class StraDualThrust(BaseCtaStrategy):
    def __init__(self, name: str, code: str, period: str = "m5", barCnt: int = 50,
                 days: int = 30, k1: float = 0.1, k2: float = 0.1):
        super().__init__(name)
        self.code, self.period, self.bar_cnt = code, period, barCnt
        self.days, self.k1, self.k2 = days, k1, k2

    def on_init(self, context: CtaContext):
        context.stra_prepare_bars(self.code, self.period, self.bar_cnt, isMain=True)
        context.stra_sub_ticks(self.code)

    def on_calculate(self, context: CtaContext):
        bars = context.stra_get_bars(self.code, self.period, self.bar_cnt, isMain=True)
        if bars is None or len(bars.closes) < self.days:
            return
        comminfo = context.stra_get_comminfo(self.code)
        lot = int(getattr(comminfo, "minlots", 100) or 100)
        # 纯信号计算与标准仓位写入
        ...
        context.stra_set_position(self.code, target_lots * lot, "signal")
```

#### （2）`strategy.json` 标准契约

所有可配置参数统一归口到顶层 `parameters`（通过 `modes` 区分 `["online"]`、`["backtest"]` 或两者通用），消除按策略 ID 硬编码特殊字段的分支：

```json
{
  "schema_version": 2,
  "id": "dual_thrust_etf",
  "name": "ETF Dual Thrust",
  "engine": "cta",
  "entrypoint": "strategy:StraDualThrust",
  "instruments": ["SSE.ETF.510300"],
  "fixed_instruments": false,
  "benchmarks": ["SSE.ETF.510300"],
  "execution": {
    "multi_instance": true,
    "position_policy": "strict",
    "required_capabilities": ["quote_tick", "history_kline"]
  },
  "market_data": {
    "online": { "mode": "wt_local", "adjustment": "none", "warmup_days": 30 },
    "backtest": { "mode": "wt_local", "adjustment": "none", "start": "2024-09-09", "end": "2024-09-13" }
  },
  "parameters": {
    "period": { "label": "K 线周期", "type": "string", "default": "m5", "options": ["m1", "m5", "d1"] },
    "barCnt": { "label": "每次读取 K 线数", "type": "integer", "default": 50, "min": 10 },
    "days": { "label": "突破计算窗口（根）", "type": "integer", "default": 30, "min": 2 },
    "k1": { "label": "上轨系数", "type": "number", "default": 0.1, "min": 0 },
    "k2": { "label": "下轨系数", "type": "number", "default": 0.1, "min": 0 },
    "allocation_cash": {
      "label": "本地仿真分账初始资金（元，0 为不启用分账）",
      "type": "number",
      "default": 0,
      "min": 0,
      "modes": ["online"]
    }
  },
  "constraints": [
    { "rule": "gte", "left": "barCnt", "right": "days", "message": "每次读取 K 线数须覆盖突破计算窗口" }
  ]
}
```

`strategies/` 下提供**零 Web 依赖的公共清单与参数解析器**，供 CLI 在线运行、CLI 回测与观衡后端同源调用（旧 `schema_version: 1` 清单在加载层自动兼容归一化为 V2 结构）。

---

### 3.2 L2 · 透明宿主代理层（`ManagedAdapter` + `GuardedContext`）

`WtEngine` 与 `WtBtEngine` 面向 Python `BaseCtaStrategy` / `BaseHftStrategy`（及可扩展的 `BaseSelStrategy`）分发回调。宿主在向引擎注册策略前，用 `ManagedCtaAdapter(user_strategy)` 或 `ManagedHftAdapter(user_strategy)` 包装用户策略实例，完整透传官方全量回调与 `Context` 只读方法：

- **CTA 全量回调与上下文透传**：`on_init`、`on_session_begin`、`on_session_end`、`on_calculate`、`on_calculate_done`（注：仅回测 `CtaMocker` 触发，在线 `CtaStraBaseCtx::on_schedule` 不调用此回调）、`on_tick`、`on_bar`、`on_condition_triggered`、`on_backtest_end`，以及包括 `stra_reload_adjustment_factors` 在内的全部 `CtaContext` 读接口。
- **HFT 全量回调与上下文透传（含 K 线复权与 Level-2 逐笔接口）**：`on_init`、`on_session_begin`、`on_session_end`、`on_tick`、`on_bar`、**`on_order_queue`（委托队列）、`on_order_detail`（逐笔委托）、`on_transaction`（逐笔成交）、`on_position`（初始持仓）**（同时保留 `on_ordque / on_orddtl / on_trans` 别名兼容）、`on_channel_ready`、`on_channel_lost`、`on_entrust`、`on_order`、`on_trade`、`on_backtest_end`；`GuardedHftContext` 对齐锁定版 `wtpy.HftContext` 标准 5 参数 `stra_buy / stra_sell` 签名，同步透传 `stra_prepare_bars` / `stra_get_bars`、`stra_reload_adjustment_factors`、`stra_get_position` 以及 **`stra_get_order_queue / stra_get_order_detail / stra_get_transaction`**（注：上游 `wtpy.HftContext` 暂未封装 L2 订阅方法，仅底层 `WtWrapper` 提供 `hft_sub_order_*`；在线模式禁用全账户盲撤 `stra_cancel_all`，要求按本实例 `localid` 逐笔 `stra_cancel`）。`GuardedCtaContext` 同步显式绑定 `wtpy.CtaContext.__alias__` 全部官方短名（如 `set_position`、`enter_long`、`sub_ticks`、`get_bars` 等）到受保护的 `stra_*` 方法，杜绝短名穿透绕过拦截。

代理层在回调与写接口边界透明完成以下横切职责：

| 拦截维度 | 拦截点 | 在线模式（`WtEngine`）行为 | 回测模式（`WtBtEngine`）行为 |
| --- | --- | --- | --- |
| **回调调度、无死锁并发顺序与心跳** | 全部策略回调（含 HFT 回报与 L2 逐笔） | **不让行情线程与交易属主线程争抢同一把阻塞锁**（避免 `on_tick -> stra_buy -> TradeOwner::call` 与 `TradeOwner -> on_trade` 跨线程互锁）：<br/>• **CTA**：顶层回调经停机门控（`stopping` 标志 + 在途计数栅栏）串行执行并刷新心跳；在线未捕获异常触发 `fail_fast` 落盘 `runtime_state="failed"` 并快败停机；<br/>• **HFT**：采用**统一回合门（`in_turn` + 局部属主权 `owns_turn`）+ 非阻塞 FIFO 信箱（`pending_events`）**——无论行情线程还是 `TradeOwner` 线程，在 `in_turn` 期间到达的事件一律深拷贝瞬态字典后入队返回、绝不阻塞也不丢弃，待当前回合退出前按严格 FIFO 排空消费，且 `finally` 仅释放本回合持有的 `owns_turn`（杜绝换手并发清理新回合队列），全程与 `enter_callback / leave_callback / stop` 停机栅栏闭环 | 直接透传，并在 `ctypes` 回调边界捕获首个未处理 Python 异常，在 `run_backtest()` 结束后显式抛出（修复原版 `wtpy` 回调吞异常导致假成功的问题，参见 [cta_port.py](../../strategies/strategy_v1_wtpy/cta_port.py)） |
| **仅观察拦截** | CTA: `stra_set_position` / `stra_enter_*` / `stra_exit_*`<br/>HFT: `stra_buy` / `stra_sell` / `stra_cancel*` | 当部署 `enable_execution == false` 时，仅输出理论交易信号日志，**不调用底层 WT 写接口**（同时宿主置 `executers=[]` 且交易插件 `writes_enabled=false`） | 不启用拦截，正常交由 `CtaMocker` / `HftMocker` 模拟撮合 |
| **双层实盘写门控（Python 前置 + 现有 C++/Proxy 兜底）** | Python 仓位/订单写接口 + 现有 `LiveTrader::writable()` / `trades.py` | **零 C++/Proxy 改动，两层协同**：<br/>1) **Python 前置门控**：调用 `driver.allow_write(session)` 提前拦截失步或停机后的新信号，防止污染 `generated/` 目标仓位；<br/>2) **复用现有 C++ 插件与 Proxy 最终门控**：针对 CTA 已登记原生条件单（`CtaStraBaseCtx::on_tick`）或执行器定时器由 C++ 直接触发发单的路径，直接复用 [LiveTrader.cpp](../../src/QmtAdapters/trader/LiveTrader.cpp) 现有的 `writable()`（每次发单实时 `verifyRuntime()` 核对 `process_generation` / 五元组 / `writes_enabled`、自然日切核验、`reconcile()` 未决命令核销及 `!stopping_` 检查）与 [trades.py](../../src/QmtAdapters/proxy/trades.py) 现有的 `CommandKey.expected` 五元组 + `phase IN (2, 5)` 栅栏；宿主收到停机请求后排空在途回调并调用现有 `qmtStopTrader(run_id)` 即可置 `stopping_ = true` 封锁后续发单 | 不适用 |
| **盘中闭合窗口守卫与主周期自愈** | CTA: `stra_prepare_bars(..., isMain=True)`、`stra_get_bars` | 针对 WT 内核“首次取线为空则不注册主周期调度”的特性，将 [MainBars](../../strategies/market_data.py) 下沉至 `ManagedCtaAdapter`：首次预热未齐时由代理层内部补订该标的 Tick 并在 `on_tick` 中按分钟限频重试主周期取线与闭合标签校验；**若用户策略未主动调用 `stra_sub_ticks`，内部预热重试 Tick 绝不转发给策略 `on_tick`**，数据恢复后无需重启自动建立主周期调度 | 由 `RangeBars.cpp` 严格校验完整历史覆盖，缺数直接报错 |
| **品种元数据驱动的规则保护** | 买卖与目标仓位接口 | **不硬编码市场限制、也不魔改上游 `wtpy/ProductMgr.py`**（上游 `ProductInfo` 未加载 `trademode`/`covermode`），而是由宿主统一解析 `commodities.json` 注入所有在线与回测 CTA/HFT 适配器，按各品种的 `trademode`（仅多头 `TM_Long`/`TM_LongT1` vs 多空双向 `TM_Both` vs `TM_None`）、`covermode` 与 `minlots` 执行校验：沪深现货自动拦截做空与非整手（HFT 买入/开仓严卡 `minlots` 整数倍，卖出/平仓校验有限正整数以允许 A 股零股清仓，由柜台/撮合做最终合法性校验）；期货/期权品种自动放行多空双向与 1 手粒度 | 读取同一套 `commodities.json` 注入 CTA 与 HFT 回测适配器执行相同规则，确保回测与各市场实盘行为一致 |
| **本地仿真分账桥接（严格读写子集与全员就绪合单）** | CTA: `on_calculate` 退出边界、`stra_get_position`、`stra_get_detail_*` 与仓位写接口 | 鉴于在线 [CtaStraBaseCtx.cpp](../../src/WtCore/CtaStraBaseCtx.cpp) 的 `on_schedule()` 调用 `on_calculate` 后直接结束本轮调度、**不会触发 `on_calculate_done`**，且主周期未注册的成员根本不会进入 `on_calculate`，首版复用现有 [DualBatch](../../strategies/paper_allocation.py) 的**同标的、同主周期**合单模型并严格区分“明确不调仓”与“未收到回调”：<br/>• **全员就绪与整批点名**：仅当**组内全部成员均完成主周期预热（`MainBars.ready`）**后才开放合单；同一根闭合 K 线 `(trading_day, bar_label)` 上，必须在**全部成员均实际进入 `on_calculate` 并明确返回当轮结果**（目标仓位或明确不调仓）后才合并调 `PaperChannel.submit()` 提交一次；**缺少任何成员（未触发回调或窗口校验跳过）则整批跳过**，下一根线重新收集。停机走 `PaperChannel.drain()`。<br/>• **写接口子集**：仅支持 `limitprice == 0` 且 `stopprice == 0` 的多头目标仓位/增减仓（`stra_set_position`、`stra_enter_long`、`stra_exit_long`）；非零限价/触发价或做空接口直接报错；<br/>• **读接口子集**：首版 `stra_get_position(code, bOnlyValid=False, userTag="")` **仅支持查询成员总持仓**；传入 `bOnlyValid=True`、非空 `userTag` 或调用 `stra_get_detail_*` 直接报错 | 普通单策略回测走原生 `CtaMocker`（保留全量条件单与标签明细语义） |
| **回测零副作用轨迹采样与示例隔离缓存** | `on_calculate`、`on_bar`、`on_tick`、`on_backtest_end` | 不采样 | **运行期严禁旁路调用 `CtaMocker::stra_get_bars`**（避免污染 `_kline_tags` 闭合状态与隐式触发 `_replayer->sub_tick`），仅从策略已有回调被动记录时间点、净值与成交；图表所需的**原价 OHLC 序列在 `run_backtest()` 结束后由 `BacktestRunner` 独立从历史源读取拼装**，确保开关轨迹采样时策略回调顺序与成交结果 100% 一致；`sample_csv` 示例回测在每次运行独立的 `out_dir/.sample-work/` 下装配只读输入与独立可写 `storage/his/`（结束后自动清理），避免并发回测竞争或误读共享样例 `.dsb` 缓存 |

#### 复杂策略可选扩展协议（兼容八 ETF 共振）

绝大多数原生 `wtpy` 策略仅使用标准 `CtaContext` / `HftContext`。针对八 ETF 共振（[strategy_v1_wtpy](../../strategies/strategy_v1_wtpy)）这类需要读取账户实时可用现金、精确 T+1 可卖份额及双序列（原价 + 等比前复权）校验的策略，L2 提供**可选的宿主服务注入钩子**：

```python
class HostAwareStrategy(Protocol):
    def bind_host(self, host: HostAccountPort) -> None: ...
```

- 仅当策略实例定义了 `bind_host` 方法时，宿主才注入统一的只读 `HostAccountPort`（在线由 `AccountQueryService` 或 `PaperChannel` 分账视图实现，回测由 `CtaMocker` 资金持仓快照实现）；
- **过渡特例说明**：八 ETF（`resonance_v1`）因存量历史逻辑仍经兼容适配对象访问 `journal` / `clock` / `factor_check` 等内部服务，在 V2 首版标注为**过渡兼容特例**；所有新接入的原生 `wtpy` 策略仅允许依赖窄 `HostAccountPort` 或纯标准 `CtaContext / HftContext`，不反向扩大通用协议。

---

### 3.3 L3 · 统一运行时宿主与可插拔通道驱动（`strategies.host`）

#### （1）可插拔通道驱动抽象（`ChannelDriver`）

为保证宿主层不与单一柜台绑定，`OnlineRunner` 将柜台准入、WT `parsers / traders` 片段生成、历史补数加载器注册、运行期通道探活与停机排空抽象为统一的 `ChannelDriver` 接口：

```python
class ChannelDriver(Protocol):
    name: str
    capabilities: frozenset[str]  # 例如 {"quote_tick", "history_kline", "spot_cash"} 或 {"quote_tick", "quote_l2", "futures"}

    def verify_and_lock(self, deployment: dict, run_id: str, writable: bool) -> DriverSession:
        """启动对账前核验连接、账户身份与写权限；writable=True 时先获取用户级稳定账户排他锁。"""

    def query_positions(self, session: DriverSession) -> AccountBaseline:
        """启动前读取柜台实时持仓、未结在挂委托（Working Orders）及未决命令核销状态，供宿主执行准入对账。"""

    def configure_engine(self, engine, wt_config: dict, session: DriverSession, writable: bool) -> None:
        """向 wt.json 注入 parsers / traders 配置并注册对应的 BaseExtDataLoader（若支持）。"""

    def allow_write(self, session: DriverSession) -> bool:
        """Python 层前置写门控：核验未收到停机信号、五元组身份未变且底层交易通道已追平就绪。"""

    def channel_state(self, session: DriverSession) -> tuple[str, str | None]:
        """返回 ('ready' | 'unverified' | 'lost' | 'identity_changed', reason) 供心跳与监控使用。"""

    def close_local_channel(self, session: DriverSession) -> bool:
        """关闭本地交易通道：原生 Trader 调用 qmtStopTrader 排空属主队列并关闭句柄；仿真分账调用 PaperChannel.drain() 轮询核实无未决合单。"""
```

| 通道驱动 | 当前状态 | 支持市场与数据粒度 | 底层绑定组件 |
| --- | --- | --- | --- |
| **`qmt_proxy`（默认首发）** | **现有基线已齐备** | 沪深 A 股与 ETF 现货（五档 Tick、1m/5m/1d K 线与复权因子、本地仿真与实盘双账本） | `ParserQmtProxy`、`TraderQmtProxy`、`QmtHistoryLoader`、`GetRuntimeInfo` 五元组核验 |
| **`ctp` / 期货驱动（规划扩展）** | 预留扩展点 | 国内商品与金融期货 / 期权（日夜盘、多空双向、平今/平昨） | WT 原生 `ParserCTP` / `TraderCTP`（或飞马/易盛等）+ 期货历史 DSB / 补数源 |
| **`xtp` / `oes` / L2 驱动（规划扩展）** | 预留扩展点 | 沪深股票 / ETF / 期权 + **Level-2 逐笔委托 / 逐笔成交 / 委托队列** | WT 原生 `ParserXTP` / `TraderXTP`（或自定义 L2 Parser）+ Tick/L2 `.dsb` 存储 |

宿主在启动时校验策略 `strategy.json` 声明的 `required_capabilities`（及订阅的品种交易所）是否被当前部署配置的 `driver` 覆盖；能力不匹配时直接给出清晰错误（例如“当前策略要求 `quote_l2` 或期货品种 `CFFEX.IF`，当前部署驱动 `qmt_proxy` 暂不支持”）。

#### （2）多市场公共基础资料与 CTA / HFT 统一行情装配

宿主在启动期首先调用 [native_runtime.py](../../src/QmtAdapters/native_runtime.py) 的 `check_strategy()` / `check_wheel()` 核验原生运行包与 `wtpy` Wheel ABI（`wtpy_abi_revision >= 7`），随后对 `ET_CTA` 与 `ET_HFT` 执行**完全统一的底座与行情装配**（不再为 HFT 拆分私有临时 `realtime` 目录或独立日历分支）：

- **交易时段与品种**：统一维护包含沪深现货时段（`SD0930`）及期货日夜盘标准时段的 `sessions.json`、覆盖 `STK` / `ETF` / 主流期货品种的 `commodities.json`（定义各品种自身的 `trademode`、`covermode`、`minlots`、`pricetick`）以及动态同步的 `contracts.json`。
- **CTA / HFT 统一共享存储、区间补数与复权**：在线与回测统一从 `storage_root` 读取版本化 `calendar/calendar.json`（自动派生 WT `holidays.json`）；`data.store` 统一挂载 `work/market` 实时 `.dmb` 库与 `history/his` 归档 `.dsb` 库（含 K 线、五档 Tick 及 L2 `ordque / orddtl / trans` 目录）；在线 `ET_CTA` 与 `ET_HFT` 统一注册 `prepare_live_history` 与驱动提供的 `BaseExtDataLoader`（如 `QmtHistoryLoader`，按策略声明对 CTA 和需要复权 K 线的 HFT 一视同仁挂载复权因子加载回调）。
- **行情跨日（`rollover`）与交易通道跨日（`keep_market_on_day_change`）解耦**：
  - **行情层统一跨日**：在线 `ET_CTA` 与 `ET_HFT` 统一启用 `env.product.rollover = true`（共用 `WtDaySessionTicker` 与 `WtWrapper` 跨日切片 `forceCopy` 保护），收盘后自动释放 `.dmb` 文件映射，次日开盘按需打开新盘中文件并刷新归档历史缓存。
  - **交易通道层按引擎状态模型分策**：CTA（目标仓位驱动）以及只读观察模式下的 HFT（`enable_execution == false`）开启 `keep_market_on_day_change = true`，跨交易日保持进程持续接收行情，仅由 `driver.allow_write()` 锁死交易写入直至次日账户基线完成重对账；**可写 HFT（`enable_execution == true`）**因 `HftStraBaseCtx` 在内存中维护笔级未结订单簿与持仓明细、且不写入 CTA `portfolio/datas.json`，**首版约定可写 HFT 须日内平仓、空仓过夜**：检测到柜台交易日切换（如 `qmtChannelState == -3`）时触发受控排空停机，次日重启由 `verify_strict_baseline` 核验账户零挂单且零持仓（检测到持仓时给出 HFT 空仓过夜专属提示）。
- **执行器与风控策略**：统一内置标准 `actpolicy.yaml`、日志模板及按品种 `minlots` 与 `covermode` 自动装配的 `WtMinImpactExeUnit` / `WtDiffMinImpactExeUnit`。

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

| `position_policy` | 首版状态与适用场景 | 宿主装配与启动前（全账户挂单 + 持仓）核验规则 |
| --- | --- | --- |
| **`strict`（默认）** | **首版开放** · 单个可写策略或单个可写策略组独占账户写入名额（装配 `WtLocalExecuter`） | 完成 `last-writer.json` 未决命令核销后，读取**全账户**实时持仓与未结在挂委托：<br/>• **在挂委托硬约束**：首版要求启动时刻账户内**无任何未结在挂委托（Working Orders == 0）**，存在任何在挂单（无论归属旧组还是手工单）均直接阻断启动并列出挂单明细，避免无法证明归属或被 `WtMinImpactExeUnit` 误撤；<br/>• **持仓基线约束**：CTA 首次空恢复目录启动要求账户内策略标的（及上一可写组遗留标的）为零持仓；同 `recovery_id` 恢复启动要求账户实际已成持仓与 `<recovery_id>/generated/portfolio/datas.json` 及 `stradata/` 成员汇总严格一致且均无未执行 `signals`（若 `portfolio` 有持仓而 `stradata/` 缺失同样阻断）；**可写 HFT 首版约定空仓过夜**，启动时若账户存在任何持仓直接阻断并输出 HFT 专属提示。 |
| **`paper_allocation`** | **首版开放** · 本地仿真（`local_paper`）单策略或同标的同周期多成员策略组独立本金分账（装配 [PaperChannel](../../strategies/paper_allocation.py)） | 禁用原生 Trader 写通道与原生 `executers`（停机走 `PaperChannel.drain()`），在用户级账户锁与分账库事务内核验仿真账户余额、冻结资金、未结委托（`_check_recovery`）与成员账本；常规空仓建账与已有账本恢复无需预检 `opening_baseline` 即可直跑，显式传入 `inventory` 接管存量外部持仓时在锁内直接核对传入接管份额与账户实时持仓完成建账；运行期在 `on_calculate` 结束屏障合单提交。 |
| **`diff`（规划预留）** | **首版不开放可写执行** · 两个独立策略组同时向同一账户下单 | 跨独立进程/策略组同时写同一账户需要另行设计跨组资金分配、T+1 仓位归属与撤单协调，单靠 `WtDiffExecuter` 无法建立安全边界；首版遇到 `position_policy == "diff"` 且 `enable_execution == true` 时直接拒绝启动。 |

#### （4）本机部署配置（`online.local.json`）与实盘路由防呆

在线独立启动不再依赖观衡预先签发 `expected.json`，环境与驱动绑定由本机 `online.local.json` 声明（顶层保留公共宿主字段，驱动专属参数放入对应配置或兼容现有 `qmt_proxy` 扁平写法）：

```json
{
  "driver": "qmt_proxy",
  "enable_execution": false,
  "storage_root": "D:/wondertrader/build/market-data",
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

- **3 级配置查找与零复制新增策略**：在线部署配置按 **命令行 `--deployment <path>` > 策略私有 `strategies/<strategy_id>/online.local.json` > 工作区公共 `strategies/online.local.json`** 顺序解析；新增一个纯 `wtpy` 策略只需放入 `strategy.json + strategy.py`，无需重复复制私有连接配置即可直接运行。CLI 回测遇到本地 `.dsb` 缺口时，同样自动从部署配置或观衡只读行情连接惰性建立补数客户端，无需手工设置 `GUANHENG_BACKTEST_QMT_CONFIG` 环境变量（兼容保留环境变量覆盖）。
- **`driver` 分派与 `qmt_proxy` 强制路由防呆**：`driver` 默认为 `"qmt_proxy"`。在 `qmt_proxy` 驱动下，`trade_route` 必填 `"local_paper"` 或 `"qmt_counter"`，启动时调用 `GetRuntimeInfo` 强制要求 `active_trade_route == cfg["trade_route"]`、`route_committed == true`、`agent_ready == true`、时钟偏差 `±2s` 且可写模式下 `writes_enabled == true`，杜绝 Proxy 切换路由后误发实盘单；后续接入 `"driver": "ctp"` 或 `"xtp"` 时，仅需在部署文件中提供对应驱动的柜台连接块，宿主与策略本身无需改动。
- **单进程多实例策略组（Portfolio）**：`OnlineRunner` 原生支持单策略运行与策略组运行——组模式下在同一 `WtEngine` 进程内实例化多个不同 `instance_name`、标的或参数的 `ManagedAdapter`，共享同一行情 Parser、交易 Trader、`WtDataStorage` 与同一把账户排他锁。

---

### 3.4 L4 · 命令行、观衡 Web 与共享状态契约

#### （1）统一 CLI 与 `--params` 覆盖

```powershell
# 在线：单策略默认参数直接启动
.\build\wtpy\Scripts\python.exe -B -m strategies.host run dual_thrust_etf

# 在线：覆盖部分参数（兼容保留各策略目录下 python run.py --params ...）
.\build\wtpy\Scripts\python.exe -B -m strategies.host run resonance_v1 --params .\eight-etf.params.json

# 在线：直接启动已登记在 <state_root>/groups.json 中的多实例策略组（与观衡共享同一 group_uid 恢复目录与分账库）
.\build\wtpy\Scripts\python.exe -B -m strategies.host run --group etf_combo_a

# 回测：同一策略类与同一参数契约独立执行回测
.\build\wtpy\Scripts\python.exe -B -m strategies.host backtest dual_thrust_etf `
  --start 2024-09-09 --end 2024-09-13 --params .\dt.params.json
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
3. **异步启动错误精准回显与 `run_id` 所有权保护**：观衡发起启动时传入预生成的 `--run-id <uuid>`；`OnlineRunner` 在任何前置校验或回调异常失败退出前，先核对 `runs/<run_id>/process.json` 所有权（若该 `run_id` 已归属其他进程则禁止覆写其 `status.json`），再将结构化错误（`error_code`, `message`）落盘 `runs/<run_id>/status.json`，页面直接展示具体失败原因。

---

## 四、现有策略向 V2 通用架构的收敛映射

| 策略 | 现有实现痛点 | V2 收敛后形态 |
| --- | --- | --- |
| **ETF Dual Thrust** (`dual_thrust_etf`) | `DualThrust.py` 混有 `heartbeat`、`MainBars`、`observe_only`、`replay`、`allocation`；独立 `runBT.py` + `qmt_online.py` | 剥离全部宿主分支还原为纯 `BaseCtaStrategy`；在线、分账、只读观察与回测均由 `ManagedCtaAdapter` + `strategies.host` 透明驱动 |
| **CTA Signal Lab** (`cta_signal_lab`) | `SignalObserver` 内手写 `heartbeat`、`MainBars`、`replay` 与只读分支 | 还原为纯 40 行 `BaseCtaStrategy`；通过部署 `enable_execution: false` 自动以仅观察模式运行 |
| **盘口高频策略** (`hft_if`) | `HftStraDemo.py` 混有 `heartbeat`、`observe_only`、`replay` | 还原为纯 `BaseHftStrategy`；`ManagedHftAdapter` 自动桥接 `on_channel_ready/lost`、写门控与回测逐笔采样 |
| **八 ETF 共振** (`resonance_v1`) | 单独维护 169 行 `run.py` + 124 行 `runBT.py` 及两套引擎装配 | 统一接入 `strategies.host` 的 `OnlineRunner` / `BacktestRunner`，仅通过可选 `bind_host(HostAccountPort)` 获取实时资金与可卖份额 |

---

## 五、分阶段实施与验收路线（首版聚焦 QMT 股票 / ETF CTA）

架构层保持对 HFT 与多市场驱动的完整接口预留，工程交付按风险隔离分四阶段推进，**首版（阶段 1～3）聚焦 QMT 股票 / ETF 的 CTA 独立启动、仿真分账与回测闭环**，HFT 在线交易与多市场扩展独立专项验收：

1. **阶段 1：构建 CTA 通用宿主、透明代理与跨新旧入口公共账户锁（`strategies/host/`，QMT Proxy 零修改）**
   - 实现 `strategy.json` V2 解析器（兼容 V1）、`ManagedCtaAdapter` + `GuardedCtaContext`（Python 前置写门控 + 复用现有 `LiveTrader::writable()` 兜底、下沉 `MainBars` 透明预热自愈、品种元数据规则校验、基于 `on_calculate` 结束屏障与 `PaperChannel.drain()` 的分账严格读写子集桥接、零副作用 `ReplayTrace` + 回测后独立原价读取、回调异常传播）；落地 `ChannelDriver` 协议与 `QmtProxyDriver`（用户级 `lock.sqlite + holder.json + last-writer.json` 账户锁，**同步接入旧入口 `online_runtime.Launch.claim_account()` 消除过渡期双写窗口**；跨组上一写者未决命令核销 + 零在挂委托与持仓基线核账、`run.json`、`current-run.json`、`stop_ready` 两阶段停机）；更新 [attribution.py](../../strategies/attribution.py) 读取 `run.json`（兼容旧 `expected.json`）。
   - **验收**：
     - 零框架依赖的最小原生 `BaseCtaStrategy`（单实例及多成员策略组）无需启动观衡即可通过 `python -m strategies.host backtest/run`（含 `--group <group_id>`）完成回测、默认参数直跑、`--params` 覆盖与优雅停机（验证 `stop-request.json -> stop_ready -> stopgrp/exit` 顺序）；
     - 验证组内多策略成员共享一把账户锁正常协同运行，而第二个独立可写策略/策略组（含阶段 1～2 旧观衡入口与新 CLI 混跑、不同 `--state-root`）在对账前被 `lock.sqlite` 阻断并从 `holder.json` 准确返回占用者身份，只读观察策略不受影响；
     - 验证 `last-writer.json` 严格顺序：核账失败时保留上一轮记录不被覆盖；留有未决命令、切换了不同 `client_id` 导致无法查证原命令、更换 `--state-root` 找不到原分账 `ledger.sqlite` 或账户存在任何未结在挂委托时，新可写启动均被可靠阻断；
     - 验证主周期启动首次取线为空时，内部补订 Tick 不向未订阅 Tick 的策略泄漏 `on_tick` 回调，且数据恢复后无需重启自动触发 `on_calculate`；
     - 验证回测开启与关闭 `ReplayTrace` 时，策略收到的回调序列与成交结果 100% 一致。
2. **阶段 2：迁移现有三个 CTA 策略至纯净形态**
   - 将 `dual_thrust_etf`（含 `local_paper` 同标的同周期多成员全员就绪合单分账）、`cta_signal_lab` 清洗为纯 `BaseCtaStrategy`，将 `resonance_v1` 接入通用宿主与 `HostAccountPort`，保留各策略目录下的薄包装 `run.py` / `runBT.py` 转发至 `strategies.host`；验证分账模式下传入非零 `limitprice / stopprice`、`bOnlyValid=True` 或非空 `userTag` 时明确报错拒绝。
   - **验收**：三个 CTA 策略在回测（含本地 DSB + QMT 区间补缺 + 复权因子）及模拟 QMT 在线交易、跨组未决命令核销、仿真分账合单与 `PaperChannel.drain()` 停机下的产出结果与迁移前一致；**专项覆盖“两成员分账组中一个成员首次取线为空时整组不发单，待数据恢复两成员均预热完成后在同一根闭合 K 线上只合单提交一次”**。
3. **阶段 3：切换观衡 Web 控制面并清理旧两阶段预检链路**
   - 观衡前端按 `strategy.json` 动态渲染参数表单并静态展示部署路由目标；观衡后端改用公共清单模块，直接以 `--params` / `--group <group_id>` + `--run-id` 调用同一宿主入口（无需先到观衡预检或确认），接入 `current-run.json` 状态发现、启动错误回显与“先等 `stop_ready` + 复核进程身份、再调 `stopgrp`”停止链路。
   - 迁移多实例策略组（[strategy_groups.py](../../apps/guanheng/guanheng_app/strategy_groups.py)）与定时自动任务后，下线 `preview` 接口、管理器 `POST /internal/strategy-preflight`、`confirmed_runs` 表与 `expected.json`；**严格保留定时自动启停/守护（`arm / guard`）的安全红线——仅允许在只读观察（`enable_execution: false`）或本地仿真（`trade_route: "local_paper"`）下启用自动任务，`qmt_counter` 实盘可写模式禁止无人值守自动拉起**。
   - **验收**：同一策略/策略组分别从 CLI 与观衡启动时，**除 `run_id`、启动时间戳、`launch_source` 及含 `run_id` 的运行路径外，归一化后的生效参数与 `wt.json` 引擎配置完全一致**；覆盖**“CLI 用 `--group <group_id>` 启动观衡已配置的策略组 -> 观衡页面识别运行态并安全排空停止 -> 随后 CLI 与观衡均可从同一 `group_uid` 恢复目录与分账账本无缝恢复”**闭环。
4. **阶段 4（独立专项验收）：HFT 代理并发闭环与多市场 / 共享账户扩展**
   - 落地 `ManagedHftAdapter` + `GuardedHftContext`（`in_turn` + `pending_events` 非阻塞回报信箱）并迁移 `hft_if`，专项压测“行情回调 `on_tick` 下单/撤单并发收到 `on_entrust / on_order / on_trade` 回报”场景，验证无死锁且 `localid` 本地登记严格先于回报消费；
   - 按需扩展期货/L2 `ChannelDriver`（如 CTP / XTP）及共享实盘账户子账本（`diff` 模式）。
