# ETF CTA 策略开发与观衡接入

本指南以沪深 300 ETF `SSE.ETF.510300` 为例。策略每根 5 分钟 K 线闭合后做一次判断。收盘价高于前 5 根收盘价的均值时，目标持仓为一手，否则为零。回测、在线观察、Proxy 本地仿真和 QMT 柜台执行共用一个策略类。

盘口与逐笔策略见 [HFT 策略配置与观衡接入](hft-strategy-guide.md)。有状态流式指标库（Python 与 Go 同源 `TA-Lib 0.8.4`）见 [CTA 有状态指标链指南](cta-indicator-guide.md)，Go 语言策略开发见 [Go 策略开发与 CLI 运行指南](go-strategy-guide.md)。

示例使用 Windows 上的工程版 wtpy。首次安装与构建见 [QMT 接入和观衡部署](qmt-setup.md) 和 [WT 原生构建](wt-native-build.md)。以下盘符和目录是示例，按本机路径替换。

## 1. 建立策略目录

在 PowerShell 中执行。

```powershell
$repo = 'D:\wondertrader'
Set-Location $repo
$python = Join-Path $repo 'build\wtpy\Scripts\python.exe'
$strategyRoot = Join-Path $repo 'strategies'
$strategyDir = Join-Path $strategyRoot 'etf_ma_demo'
New-Item -ItemType Directory -Force $strategyDir | Out-Null
```

将下面两个文件保存到 `$strategyDir`，使用 UTF-8 编码。观衡按策略根目录下的 `strategy.json` 发现策略，支持根目录下一层和两层。每个清单的 `id` 要唯一。V2 宿主会创建在线 `WtEngine` 或回测 `WtBtEngine`，这两个文件即可接入。

### strategy.py

```python
from statistics import fmean

from wtpy import BaseCtaStrategy


class EtfMovingAverage(BaseCtaStrategy):
    def __init__(
        self, name: str, code: str, period: str = "m5",
        bar_count: int = 12, window: int = 5, lot: int = 100,
    ):
        super().__init__(name)
        self.code = code
        self.period = period
        self.bar_count = bar_count
        self.window = window
        self.lot = lot

    def on_init(self, context):
        context.stra_prepare_bars(
            self.code, self.period, self.bar_count, isMain=True,
        )
        context.stra_log_text(
            f"{self.name()} ready: {self.code} {self.period}, window={self.window}"
        )

    def on_calculate(self, context):
        bars = context.stra_get_bars(
            self.code, self.period, self.bar_count, isMain=True,
        )
        if bars is None or len(bars.closes) <= self.window:
            return

        current_close = float(bars.closes[-1])
        prior_average = fmean(bars.closes[-self.window - 1:-1])
        target = self.lot if current_close > prior_average else 0
        position = context.stra_get_position(self.code)
        context.stra_log_text(
            f"{self.code} close={current_close:.4f} ma={prior_average:.4f} "
            f"position={position:g} target={target}"
        )
        if target != position:
            context.stra_set_position(self.code, target, "etf_ma")
```

| wtpy 接口 | 在示例中的作用 |
| --- | --- |
| `BaseCtaStrategy`、`super().__init__(name)` | 声明原生 CTA 策略并注册实例名。宿主从标的列表注入 `code`，从参数清单注入同名字段，并按品种资料传入 `lot` |
| `on_init(context)`、`stra_prepare_bars(code, period, count, isMain=True)` | 初始化时预热 K 线，并将该标的与周期设为 CTA 主周期。一个实例只指定一个主周期 |
| `on_calculate(context)` | 主周期调度触发时计算信号。较早的 `window` 根作为均值窗口，最后一根用于比较。预热不足时跳过本次计算 |
| `stra_get_bars(code, period, count, isMain=True)` | 读取最多 `count` 根 K 线，`bars.closes` 按时间从早到晚排列。在线从本地历史与盘中数据取线，回测从本地正式历史取线 |
| `stra_get_position(code)` | 获取策略当前持仓。沪深 ETF 的目标和持仓以份数表示 |
| `stra_set_position(code, qty, usertag)` | 提交目标总持仓。例如已有 100 份且目标为 100 份，目标没有变化。目标为零表示退出该持仓，柜台或撮合仍按可卖份额和交易规则执行 |
| `stra_log_text(message)` | 把价格、信号和目标写进运行日志，用于核对回测与在线信号 |

需要逐笔观察时，在 `on_init` 加 `context.stra_sub_ticks(self.code)`，并实现 `on_tick(self, context, stdCode, newTick)`。CTA 示例只在 K 线闭合时决策，因此省略了这个回调。在线 Tick 由业务 QMT Proxy 提供，盘中分钟线由 QuoteFactory 合成写入 `.dmb`。策略无需自行配置 Loader。行情文件路径见 [WT 行情边界](specs/qmt-raw-bars-loader.md)。

### strategy.json

```json
{
  "schema_version": 2,
  "id": "etf_ma_demo",
  "version": "v1",
  "name": "ETF 均线 CTA",
  "engine": "cta",
  "entrypoint": "strategy:EtfMovingAverage",
  "instruments": ["SSE.ETF.510300"],
  "fixed_instruments": true,
  "benchmarks": ["SSE.ETF.510300"],
  "execution": {
    "multi_instance": false,
    "position_policy": "strict",
    "required_capabilities": ["quote_tick", "history_kline"]
  },
  "market_data": {
    "online": {
      "mode": "wt_local",
      "adjustment": "none",
      "require_complete": true
    },
    "backtest": {
      "mode": "wt_local",
      "adjustment": "none",
      "require_complete": true,
      "start": "2026-12-07",
      "end": "2026-12-11"
    }
  },
  "parameters": {
    "period": {
      "label": "K 线周期",
      "type": "string",
      "default": "m5",
      "options": ["m1", "m5"]
    },
    "bar_count": {
      "label": "预热根数",
      "type": "integer",
      "default": 12,
      "min": 3
    },
    "window": {
      "label": "均值窗口",
      "type": "integer",
      "default": 5,
      "min": 2
    }
  },
  "constraints": [
    {
      "rule": "gt",
      "left": "bar_count",
      "right": "window",
      "message": "预热根数须大于均值窗口"
    }
  ]
}
```

- `entrypoint` 的 `strategy` 对应 `strategy.py`，后半部分是类名。宿主按构造参数名注入清单值。单标的用 `code`，多标的策略可声明 `instruments` 参数。
- `parameters` 由观衡渲染成表单。CLI 用 `--params` 覆盖本次运行，缺省字段沿用清单。回测和在线都校验约束。
- `fixed_instruments: true` 固定本例标的。若另写允许选择标的的策略，可改为 `false`，账户及标的仍须有对应 WT 品种和合约资料。
- `market_data` 将在线与回测的取数口径分别声明。这里使用原价。本例回测日期是默认值，替换成已有本地归档的交易日。
- `strict` 让一个可写策略组使用账户执行通道。本例单实例、单标的。永久只做观察的策略可以在 `execution` 设置 `"read_only": true`，该属性也会阻止仿真和实盘写入。本例通过部署配置逐步启用执行。

### 使用宿主有状态指标链（`context.indicators`）

策略需要增量指标（`SMA`、`EMA`、`MACD` 或任意单序列 `TA-Lib 0.8.4` `talib.stream` 指标如 `RSI`、`ATR`、`BBANDS`、`STOCH`）时，不需要手写 `deque` 或 `statistics.fmean`，可直接使用宿主挂载的 `context.indicators`。完整 API、多标的/多周期用法与 Go 对照见 [CTA 有状态指标链指南](cta-indicator-guide.md)。

将上面的 `strategy.py` 改写为指标链版本：

```python
from wtpy import BaseCtaStrategy


class EtfMovingAverage(BaseCtaStrategy):
    def __init__(
        self, name: str, code: str, period: str = "m5",
        bar_count: int = 60, window: int = 5, lot: int = 100,
    ):
        super().__init__(name)
        self.code = code
        self.period = period
        self.bar_count = bar_count
        self.window = window
        self.lot = lot

    def on_init(self, context):
        # is_main=True 会自动完成 stra_prepare_bars / MainBars 登记与收线事件订阅，勿再重复调用 stra_prepare_bars
        h = context.indicators.register_series(
            self.code, self.period, warmup_bars=self.bar_count, is_main=True,
        )
        h.bind_sma("ma", self.window)
        h.bind_talib("rsi14", "RSI", timeperiod=14)
        context.stra_log_text(
            f"{self.name()} ready: {self.code} {self.period}, window={self.window}"
        )

    def on_calculate(self, context):
        snap = context.indicators.snapshot(self.code, self.period)
        if snap is None or not snap.aligned or not snap.all_ready:
            return

        current_close = snap.bar.close
        ma_value = snap.sma["ma"].value          # 亦可通过 snap.values["ma"].value 读取
        rsi_value = snap.values["rsi14"].value
        target = self.lot if (current_close > ma_value and rsi_value < 70) else 0
        position = context.stra_get_position(self.code)
        context.stra_log_text(
            f"{self.code} close={current_close:.4f} ma={ma_value:.4f} "
            f"rsi={rsi_value:.2f} position={position:g} target={target}"
        )
        if target != position:
            context.stra_set_position(self.code, target, "etf_ma_ind")
```

使用要点：
- **同步清单预热根数**：将 `strategy.json` 中的 `parameters.bar_count.default` 同步改为 `60`（与上方构造参数默认值一致），以满足 `RSI(14)` 至少 15 根的预热要求。
- **严格按序列绑定**：多标的共用同一套指标时，用 `for` 循环分别 `register_series` 后绑定；冻结后禁止再绑定。
- **不重复登记主周期**：`register_series(..., is_main=True)` 内部已接管 `stra_prepare_bars` / `MainBars`；在线 `online_bars` 当前仅支持 `m1`、`m5`、`d1` 主周期。
- **多输出指标**：如 `h.bind_talib("boll", "BBANDS", timeperiod=20, nbdevup=2.0, nbdevdn=2.0)`，在 `snap.multi["boll"]["upperband"]` 读取。

## 2. 在观衡发现并登记策略

1. 在工程根目录执行 `.\scripts\start-guanheng.cmd`，从观衡启动器打开 Web。
2. 在「系统管理 → WT 策略服务」确认「策略目录」是 `$strategyRoot` 对应的绝对路径，并核对回测目录。在线步骤在「受管策略组登记」中把下面的条目加入现有 JSON 对象，保留其他组。`directory` 相对于策略根目录，`strategy_id` 与 `strategy_version` 对应清单的 `id` 与 `version`。启用「允许观衡启停在线策略组」，保存并重启 Guanheng Server。
3. 在「策略 → 运行控制与组合管理」点击「新建组合」，选择已授权的编号，例如 `etf_ma_group`。名称可填「ETF 均线组合」，策略模板选择「ETF 均线 CTA」。本例保留一个成员，首次验收可以先留空定时启停并关闭异常重启。
4. 保存后可在「策略」页检查组合、参数、当前部署和启动预览。保存组合定义与启动运行是两个动作。只做回测时，可以直接在「回测记录」选策略。

```json
{
  "etf_ma_group": {
    "strategy_id": "etf_ma_demo",
    "strategy_version": "v1",
    "directory": "etf_ma_demo"
  }
}
```

## 3. 跑正式历史回测

在「系统管理 → 行情采集」确认行情根、交易日历以及选定标的的归档。默认 `m5` 用 `<storage_root>/history/his/min5/SSE/510300.dsb`，选 `m1` 时使用 `min1`。准备起止日期内的数据和开始日期之前的预热数据。通过「区间补数」发布缺失历史后再跑回测。

**观衡页面**进入「回测记录 → 新建回测」，选择「ETF 均线 CTA」。填起止日期，默认用 `m5`、预热 12 根、均值窗口 5 根。运行完成后核对报告的数据来源、生效参数、净值和成交。失败时查看回测目录下 `.jobs/<编号>/run.log`。

**PowerShell** 可独立使用观衡发布的 `market_data.json`，它包含 `storage_root`、`calendar_file` 和适用的共享时段路径。将 `$marketDataConfig` 指向当前生效版本，把日期换成已有归档的区间。以下参数覆盖将均值窗口改为 6 根。

```powershell
$marketDataConfig = 'D:\wondertrader\build\guanheng-manager\config\<当前配置版本>\market_data.json'
$params = Join-Path $env:TEMP 'etf-ma-demo.params.json'
'{"window":6}' | Set-Content -Encoding Ascii $params

& $python -B -m strategies.host backtest etf_ma_demo `
  --strategy-root $strategyRoot --market-data-config $marketDataConfig `
  --start 2026-12-07 --end 2026-12-11 --params $params
```

CLI 默认将结果写到 `build/backtests/etf_ma_demo/<运行编号>/`。核对 `run-settings.json`、资金及成交文件。正式回放使用本地 DSB，在回测窗口之前按实际可用记录预热。可先跑随包的 Dual Thrust 样本验证引擎，再跑本例验证正式归档。

```powershell
& $python -B -m strategies.host backtest dual_thrust_etf `
  --strategy-root $strategyRoot --start 2019-01-02 --end 2019-01-08
```

## 4. 配置在线观察和本地仿真

在管理器为**业务 QMT Proxy** 准备策略客户端连接包。在「交易路由与账本」选择「Proxy 本地仿真撮合」，核对仿真账户的起始资金、费率和持仓。启动相应 QMT Agent、业务 Proxy 和托管行情采集。在交易时间验证盘中 K 线，先确认 QuoteFactory 使用同一个行情根目录。

将以下私有配置保存为 `$strategyDir/online.local.json`。修改路径与身份值。连接包和私有部署文件保留在部署机器上。

```json
{
  "driver": "qmt_proxy",
  "client": "D:/wondertrader/build/guanheng-manager/connections/strategy/active/client.json",
  "source_id": "REPLACE_WITH_BUSINESS_PROXY_SOURCE_ID",
  "binding_id": "REPLACE_WITH_ACCOUNT_BINDING_ID",
  "trade_route": "local_paper",
  "state_root": "D:/wondertrader/build/guanheng-manager",
  "stubs": "D:/wondertrader/build/qmt-stubs",
  "sdk_library": "D:/wondertrader/build/wt-native/runtime/QmtProxySdk.dll",
  "parser_library": "D:/wondertrader/build/wt-native/runtime/ParserQmtProxy.dll",
  "trader_library": "D:/wondertrader/build/wt-native/runtime/TraderQmtProxy.dll",
  "enable_execution": false
}
```

| 配置 | 填写内容 |
| --- | --- |
| `client` | 业务 Proxy 的策略客户端连接包内 `client.json`。证书和其他相对路径文件与它一起保留 |
| `source_id`、`binding_id` | 从实际业务 Proxy 实例与账号绑定读取。绑定 ID 是系统的账户标识 |
| `trade_route` | 与业务 Proxy 当前生效路由一致。仿真填 `local_paper`，QMT 柜台填 `qmt_counter` |
| `state_root` | 管理器状态目录。用 CLI 启动观衡已登记的组时，两者使用同一目录和同一操作系统用户 |
| `stubs` 和三个 DLL | 改为本机生成目录，DLL 使用同一轮构建的运行包 |
| 行情路径 | 受管部署从管理器的状态目录读取共享配置。若需要显式指定，可在部署内加入 `market_data_config` 指向生效的 `market_data.json` |
| `enable_execution` | `false` 用于在线观察信号，`true` 允许宿主在路由、权限、持仓等校验通过后执行 |

先在观衡「策略」页启动该组，预览核对为在线观察，检查日志有初始化和每根主周期的信号。也可以用以下命令测试单策略，或启动观衡登记的同一组。两条命令择一执行，并先停掉观衡中已运行的实例。

```powershell
$deployment = Join-Path $strategyDir 'online.local.json'
$stateRoot = Join-Path $repo 'build\guanheng-manager'

& $python -B -m strategies.host run etf_ma_demo `
  --strategy-root $strategyRoot --deployment $deployment --state-root $stateRoot

# 已登记组合的启动命令
& $python -B -m strategies.host run --group etf_ma_group `
  --strategy-root $strategyRoot --deployment $deployment --state-root $stateRoot
```

验收仿真写入时，先正常停止观察进程。在业务 Proxy 的「对外接入与证书」授权该策略客户端交易，确认预览的路由为 `local_paper`，再将 `enable_execution` 改为 `true`，按同一入口启动。在连续竞价时段核对信号、仿真委托、成交、资金和持仓。仿真成交依赖随后到达的盘口、价格与数量，信号产生后可能先看到在挂委托。

## 5. 切换到 QMT 柜台实盘

1. **停止仿真策略并确认排空。** 从观衡停止该组，确认进程退出，检查未决委托和交易回报。仿真账本保留在本地，实盘使用独立账户状态和恢复目录。
2. **切业务 Proxy 的路由。** 在「交易路由与账本」切换到 QMT 柜台，按管理器提示完成应用。确认 QMT 已登录正确账户、Agent 就绪、Proxy 显示 `qmt_counter`。准备有权访问该绑定的策略客户端，核对 `writes_enabled`。
3. **更新私有部署。** 将 `trade_route` 改为 `qmt_counter`。若实际客户端包、`source_id` 或 `binding_id` 发生变化，填写对应新值。首轮将 `enable_execution` 设为 `false` 并核对运行预览和柜台账号。确认后正常停止观察，再将其设为 `true`。
4. **从观衡确认可写启动。** 核对组合、策略版本、标的、路由、绑定及账本后确认。示例使用 `strict`，宿主会检查账户排他锁、未决命令、全账户在挂委托和持仓基线。如果真实账户已有仓位或挂单，先核实归属和目标状态。账户或持仓不符时保持停止，保留既有运行记录供对账。CLI 可沿用上节的命令和更新后的部署配置，已有观衡组合优先用观衡确认启动。
5. **检查首轮执行。** 在观衡核对进程状态与交易就绪，确认每笔委托、成交和持仓变更都对应策略信号。需验证次日恢复时，启用托管采集，配置组合的启动时间并正常收盘排空。实盘组合的异常重启保持关闭。托管调度会在次交易日复核身份和持仓再启动。

这套步骤使用专用账户的 `strict` 执行。如果多个策略成员需要共享一个柜台账户并按成员分账，按 [策略资金与持仓分账](strategy-allocation-design.md) 配置组合、初始资金和 `live_allocation_rules`，再走首次实盘持仓确认。

## 验收与排查

| 现象 | 先核对 |
| --- | --- |
| 策略列表没有新策略 | 生效的策略根目录、两份文件的相对位置、唯一 ID、`entrypoint` 类名和清单约束 |
| 有 Tick、主周期没有信号 | QuoteFactory 是否已为该标的更新 `.dmb`，主周期是否已闭合，历史与盘中数据是否满足预热根数 |
| 使用 `context.indicators` 后 `on_calculate` 被跳过或 `all_ready` 长期为 `False` | `warmup_bars` 是否大于最长指标所需根数（`lookback + 1`）、是否重复调用了 `stra_prepare_bars`、历史数据是否存在缺口（停牌日线可显式设 `allow_sparse_bars=True`）或在线主周期是否为 `m1`/`m5`/`d1` |
| 回测缺线或报告为空 | 选定的周期、交易日历覆盖、正式 DSB 及起始日期前的预热。用 `run-settings.json` 核对生效参数 |
| Proxy 身份或执行条件不符 | 当前生效路由、业务实例来源、账户绑定、证书写权限、Agent 就绪状态和时钟 |
| 启动后看不到仿真委托 | `enable_execution`、当前路由、策略日志里的目标与已有持仓是否不同，以及交易时段 |
| 实盘持仓核验失败 | 对照柜台挂单、持仓和该账户的恢复记录，先核销未决指令，再按策略组执行方式对账 |
