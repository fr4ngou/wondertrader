# CTA 有状态指标链指南（Python & Go）

本文说明如何在 **Python (`wtpy` + `TA-Lib 0.8.4` `talib.stream`)** 和 **Go (`wondertrader/wtgo` + 官方纯 Go `ta-lib.github.io/go v0.8.4`)** 两套 CTA 策略宿主中使用同步有状态指标链。

- Python 策略开发与观衡接入：[ETF CTA 策略开发与观衡接入](etf-cta-strategy-guide.md)
- Go 策略开发与 CLI 运行：[Go 策略开发与 CLI 运行指南](go-strategy-guide.md)

---

## 1. 两边共用的设计契约

Python 与 Go 指标链采用一致的心智模型，策略代码无需手写滑动缓冲区、去重逻辑或前瞻保护：

1. **严格按序列显式绑定**：所有指标绑定在唯一的 `(标的, 周期, 复权)` 序列键上（`SSE.ETF.510300` / `SSE.ETF.510300-` / `SSE.ETF.510300+` 与不同周期严格隔离），**不设隐式全局模板**。多标的共用同一套指标时，用显式 `for` 循环分别绑定。不同序列允许使用相同的指标名（例如 `m5` 和 `m15` 都叫 `"sma"`）。
2. **先绑定、后预热（冻结保护）**：必须在预热/首个 K 线到达前完成所有注册与绑定；冻结后再调用绑定会抛出 `IndicatorChainFrozenError`（Python）或返回 `ErrAlreadyFrozen`（Go）。
3. **只喂已闭合 K 线、同根不可变快照**：每根闭合 K 线同步推进所有绑定指标，产出绑定了该根 `Bar` 和 `close_time` 的不可变快照（Python 使用 `MappingProxyType`，Go `Snapshot.Clone()` 深拷贝全部 map）。未达到就绪条件的指标显式标记 `ready=False`（Python 数值为 `math.nan`），策略只看 `all_ready` / `AllReady` 或单个指标的 `ready` / `Ready`。
4. **去重、迟到丢弃与缺线处理**：相同闭合时间的重复 K 线去重（Python 会额外校验 OHLCV/`settle`/`hold` 冲突并抛 `BarConflictError`）；更早的迟到线丢弃；缺中间线时不会越过缺口先喂 `EMA`/`MACD`/`RSI`/`ATR`。
5. **跨交易日延续状态**：`on_session_end` / `OnSessionEnd` **不会**重置连续指标状态，仅在显式重置、注销或进程结束时释放。
6. **无第三方句柄泄漏**：策略层仅接触纯 Python dataclass 或纯 Go struct，不直接依赖 `talib.stream` 句柄或 `ta-lib.github.io/go` 类型。

---

## 2. Python 侧：`context.indicators` + `TA-Lib 0.8.4` `talib.stream`

实现入口：[strategies/host/indicators.py](../strategies/host/indicators.py)（同时在 `strategies.host` 导出 `IndicatorChain`、`IndicatorSnapshot`、`MultiValueSnapshot`、`ValueSnapshot`、`MACDResult`、`SessionCloseResolver` 等）。

### 2.1 注册主周期与副周期

在 `BaseCtaStrategy.on_init(self, context)` 中直接通过 `context.indicators.register_series(...)` 注册：

```python
h = context.indicators.register_series(
    std_code,
    period,                # 显式倍率：m1、m5、m15、m30、m60、d1
    warmup_bars=64,        # 历史预热根数（须大于最长指标所需最小根数）
    is_main=False,         # 主周期设为 True（每个策略实例仅一个）
    required=True,         # True 时若本轮未对齐会跳过 on_calculate
    session_id=None,       # 缺省自动从品种资料读取并对齐 sessions.json
    allow_sparse_bars=False,  # 对停牌/稀疏 d1 可显式设 True（不会伪造假线）
)
```

> **重要**：设置 `is_main=True` 时，宿主会自动完成主周期 `stra_prepare_bars` / `MainBars` 登记并按位置参数订阅 `stra_sub_bar_events`，**不要**再对同一主周期重复调用 `context.stra_prepare_bars(..., isMain=True)`。在线模式下，托管 `online_bars` 当前仅支持 `m1`、`m5`、`d1` 作为主周期。

### 2.2 绑定指标（快捷方法 + 通用 `bind_talib`）

`SeriesHandle` 支持链式调用：

| 方法 | 说明 | 快照读取位置 |
| --- | --- | --- |
| `h.bind_sma(name, window)` | `SMA(close, window)`（就绪需 `window` 根） | `snap.sma[name]` 与 `snap.values[name]`（`ValueSnapshot`） |
| `h.bind_ema(name, window)` | `EMA(close, window)`（就绪需 `window` 根） | `snap.ema[name]` 与 `snap.values[name]`（`ValueSnapshot`） |
| `h.bind_macd(name, fast=12, slow=26, signal=9)` | `MACD(close, fast, slow, signal)`（就绪需 `slow + signal - 1` 根） | `snap.macd[name]`（`MACDResult(dif, signal, hist, ready)`） |
| `h.bind_talib(name, func_name, *, price=None, **params)` | 通用封装任意单序列 `talib.stream` 指标（自动解析输入字段、输出字段名与 `lookback`，`min_bars = lookback + 1`） | 单输出：`snap.values[name]`；多输出：`snap.multi[name]`（`MultiValueSnapshot`） |

`bind_talib` 参数与输入校验要点：
- **支持自动抽取的 K 线字段**：`open`、`high`、`low`、`close`、`volume`、`settle`、`hold`，以及仅用于 `price=` 覆盖单输入指标的合成价 `hl2`、`hlc3`、`ohlc4`（例如 `h.bind_talib("ema_hlc3", "EMA", price="hlc3", timeperiod=10)`）。
- **多输出字典访问**：`MultiValueSnapshot` 实现完整只读映射协议（`boll["upperband"]`、`.get()`、`in`、`len()`、`iter()`、`.keys()`、`.values()`、`.items()`），`fields` 为不可变 `MappingProxyType`。
- **绑定期快速失败**：函数名大小写自动归一化；冻结/重名校验在导入 `talib` 前执行；拒绝未知参数名、`bool` 参数、非正周期、`fastperiod >= slowperiod`、多序列/动态周期函数（如 `BETA`、`CORREL`、`ADD`、`MAVP`），以及对多输入指标（如 `ATR`）误传 `price=`。
- **区分位置**：`bind_sma`/`bind_ema` 同时镜像进 `snap.values`；`bind_macd` 仅在 `snap.macd`；`bind_talib(..., "MACD", ...)` 按多输出规则落在 `snap.multi`（键为 `macd`、`macdsignal`、`macdhist`）。

### 2.3 Python 完整示例

#### 示例 A：单标的组合多类指标（`SMA` + `MACD` + `RSI` + `ATR` + `BBANDS` + `STOCH`）

```python
from wtpy import BaseCtaStrategy


class EtfIndicatorDemo(BaseCtaStrategy):
    def __init__(self, name: str, code: str = "SSE.ETF.510300", period: str = "m5", lot: int = 100):
        super().__init__(name)
        self.code = code
        self.period = period
        self.lot = lot

    def on_init(self, context):
        h = context.indicators.register_series(self.code, self.period, warmup_bars=60, is_main=True)
        h.bind_sma("sma20", 20).bind_macd("macd", 12, 26, 9)
        h.bind_talib("rsi14", "RSI", timeperiod=14)
        h.bind_talib("atr14", "ATR", timeperiod=14)  # 自动喂 high, low, close
        h.bind_talib("boll", "BBANDS", timeperiod=20, nbdevup=2.0, nbdevdn=2.0)
        h.bind_talib("stoch", "STOCH", fastk_period=9, slowk_period=3, slowd_period=3)

    def on_calculate(self, context):
        snap = context.indicators.snapshot(self.code, self.period)
        if snap is None or not snap.aligned or not snap.all_ready:
            return

        ma20 = snap.sma["sma20"].value          # 等价于 snap.values["sma20"].value
        dif = snap.macd["macd"].dif
        dea = snap.macd["macd"].signal
        rsi = snap.values["rsi14"].value
        atr = snap.values["atr14"].value
        upper = snap.multi["boll"]["upperband"]
        slowk = snap.multi["stoch"]["slowk"]
        slowd = snap.multi["stoch"]["slowd"]

        pos = context.stra_get_position(self.code)
        target = self.lot if (snap.bar.close > ma20 and dif > dea and rsi < 70 and slowk > slowd and atr > 0 and snap.bar.close < upper) else 0
        if target != pos:
            context.stra_set_position(self.code, target, "ind_sig")
```

#### 示例 B：多周期（`m5` 主周期 + `m15` 副周期）与多标的循环

```python
def on_init(self, context):
    # 主周期 + 多标的显式循环（按各自序列独立维护状态，允许同名）
    h_main = context.indicators.register_series("SSE.ETF.510300", "m5", warmup_bars=60, is_main=True)
    h_main.bind_sma("sma", 20).bind_talib("rsi14", "RSI", timeperiod=14)

    for code in ("SSE.ETF.510050", "SZSE.ETF.159915"):
        h = context.indicators.register_series(code, "m5", warmup_bars=60, required=False)
        h.bind_sma("sma", 20).bind_talib("rsi14", "RSI", timeperiod=14)

    # 较慢副周期：在主周期尚未抵达该副周期收盘点时，自动继承上一已闭合副周期快照（绝不引入未来线）
    h_m15 = context.indicators.register_series("SSE.ETF.510300", "m15", warmup_bars=30, required=False)
    h_m15.bind_ema("trend_ema", 20)
```

---

## 3. Go 侧：`pkg/indicator` + 官方纯 Go `ta-lib.github.io/go v0.8.4`

实现入口：
- 策略公开包：[wtgo/pkg/indicator/chain.go](../wtgo/pkg/indicator/chain.go)（零 `ta-lib.github.io/go` 直接导入与零第三方类型泄露）
- 内部流式封装：[wtgo/internal/talibind/indicators.go](../wtgo/internal/talibind/indicators.go) 与 [wtgo/internal/talibind/generic.go](../wtgo/internal/talibind/generic.go)（`ta-lib.github.io/go@v0.8.4`，**BSD-3-Clause** 纯 Go 零依赖实现，详见 [wtgo/THIRD_PARTY_NOTICES.md](../wtgo/THIRD_PARTY_NOTICES.md)）

所有内置及通用流式指标均直接基于 TA-Lib 0.8.4 原生 O(1) 状态流（`*Open` + `Update`），仅在预热期缓存 `lookback + 1` 根 K 线，并经 **250,000 根 K 线**长运行堆内存验证（`ΔHeap ≈ 1.1 KB`）。

### 3.1 注册序列、15 个内置强类型指标与通用 `BindTALib`

先通过 `ch.RegisterSeries(code, period)` 或 `ch.RegisterSeriesKey(key)` 获取 `*indicator.SeriesHandle`，再按需绑定（同一序列禁止重名，不同序列允许重名）：

| 绑定方法（`*SeriesHandle`） | `Snapshot` 读取字段 | 类型与子字段 | `Ready()` 最少 K 线数（均含有限值检查） |
| --- | --- | --- | --- |
| `BindSMA(name, window)` | `snap.SMA[name]`（镜像至 `snap.Values[name]`） | `ValueSnapshot{Value, Ready}` | `SMALookback + 1`（`window`） |
| `BindEMA(name, window)` | `snap.EMA[name]`（镜像至 `snap.Values[name]`） | `ValueSnapshot{Value, Ready}` | `EMALookback + 1`（`window`） |
| `BindMACD(name, fast, slow, signal)` | `snap.MACD[name]` | `MACDResult{DIF, Signal, Hist, Ready}` | `MACDLookback + 1`（`slow + signal - 1`） |
| `BindRSI(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `RSILookback + 1`（`window + 1`） |
| `BindRMA(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `RMALookback + 1`（`window`） |
| `BindSMMA(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `RMALookback + 1`（Wilder SMMA = RMA） |
| `BindStdDev(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `STDDEVLookback + 1`（`window`） |
| `BindCCI(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `CCILookback + 1`（`window`，直接传 H/L/C） |
| `BindATR(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `ATRLookback + 1`（`window + 1`） |
| `BindATRP(name, window)` | `snap.Values[name]` | `ValueSnapshot{Value, Ready}` | `NATRLookback + 1`（TA-Lib `NATR = ATR / Close * 100`） |
| `BindBOLL(name, window, k)` | `snap.BOLL[name]` | `BOLLResult{Upper, Middle, Lower, StdDev, Width, Ready}` | `BBANDSLookback + 1`（`window`） |
| `BindSTOCH(name, kWindow, dWindow)` | `snap.STOCH[name]` | `STOCHResult{K, D, Ready}` | `STOCHLookback + 1`（`kWindow + dWindow - 1`） |
| `BindADX(name, window)` | `snap.ADX[name]` | `ADXResult{ADX, PlusDI, MinusDI, Ready}` | `ADXLookback + 1`（`2 * window`） |
| `BindKeltner(name, emaWindow, atrWindow, mult)` | `snap.Keltner[name]` | `KeltnerResult{Upper, Middle, Lower, Ready}` | `KCLookback + 1`（TA-Lib `KC`） |
| `BindSuperTrend(name, atrWindow, mult)` | `snap.SuperTrend[name]` | `SuperTrendResult{Value, UpperBand, LowerBand, Direction, Ready}` | `SUPERTRENDLookback + 1`（TA-Lib `SUPERTREND`） |
| `BindTALib(name, funcName, params)` / `BindTALibWithPrice(name, funcName, price, params)` | 单输出进 `snap.Values[name]`；多输出进 `snap.Multi[name]` | `ValueSnapshot` / `MultiValueSnapshot{Fields, Ready}` | `func.Lookback + 1`（覆盖官方 250 个流式指标，如 `WMA`/`MFI`/`OBV`/`SAR`/`AROON`/`STOCHRSI`） |
| `BindCustom(name, factory)` | `snap.Custom[name]` | `CustomResult{Values map[string]float64, Ready}` | 由自定义实现决定 |

> **非有限值保护**：所有指标在收到 `NaN` / `±Inf` 输入时均在调用 TA-Lib `Update` 之前拦截，置该轮 `Ready() = false` 而不毒化流式状态，后续有限 K 线到来时继续沿用原状态流推进（为保障实盘不断流，此处有意区别于 batch 对 `NaN` 的永久传播）。

### 3.2 Go 自定义指标扩展示例（`BindCustom`）

`BindCustom` 接受 `func() (indicator.CustomIndicator, error)`（在锁外调用 `factory()`，避免回调重入死锁）：

```go
type rollingVWAP struct {
    win   int
    pvs   []float64
    vols  []float64
    head  int
    count int
}

func newRollingVWAP(win int) indicator.CustomFactory {
    return func() (indicator.CustomIndicator, error) {
        return &rollingVWAP{win: win, pvs: make([]float64, win), vols: make([]float64, win)}, nil
    }
}

func (v *rollingVWAP) Push(bar cta.Bar) map[string]float64 {
    tp := (bar.High + bar.Low + bar.Close) / 3.0
    v.pvs[v.head] = tp * bar.Volume
    v.vols[v.head] = bar.Volume
    v.head = (v.head + 1) % v.win
    v.count++
    var pvSum, volSum float64
    n := v.count
    if n > v.win {
        n = v.win
    }
    for i := 0; i < n; i++ {
        pvSum += v.pvs[i]
        volSum += v.vols[i]
    }
    val := tp
    if volSum > 0 {
        val = pvSum / volSum
    }
    return map[string]float64{"vwap": val}
}

func (v *rollingVWAP) Ready() bool { return v.count >= v.win }
```

### 3.3 Go 完整示例（单序列与多标的）

```go
ch := indicator.NewChain()
hMain, err := ch.RegisterSeries("SSE.ETF.510300", "m5")
if err != nil {
    return err
}
_ = hMain.BindBOLL("boll", 20, 2.0)
_ = hMain.BindRSI("rsi14", 14)
_ = hMain.BindSuperTrend("st", 10, 3.0)
_ = hMain.BindCustom("vwap20", newRollingVWAP(20))

// 多标的按需循环注册（各序列状态严格隔离）
for _, code := range []string{"SSE.ETF.510050", "SZSE.ETF.159915"} {
    h, err := ch.RegisterSeries(code, "m5")
    if err != nil {
        return err
    }
    _ = h.BindSMA("sma", 20)
}
```

配合 CTA 生命周期调用（完整策略示例见 [wtgo/strategies/macdcross/strategy.go](../wtgo/strategies/macdcross/strategy.go) 与 [Go 策略开发与 CLI 运行指南](go-strategy-guide.md)）：
- `OnInit`：`bars, err := ctx.RegisterMainBars(code, period, barCnt)` → `ch.Warmup(key, bars)`（同时冻结绑定）
- `OnBar`：`ch.OnBar(key, bar)`
- `OnCalculate`：`snap, st, err := ch.EnsureBarAndSnapshot(ctx, key, curDate, curTime)`（若缺失最多做一次本地 `GetBars` 补查，仍缺则返回 `indicator.StatusSkippedMissing` 并跳过本轮）

---

## 4. Python 与 Go 跨语言数值一致性（同源 `TA-Lib 0.8.4`）

Python（`TA-Lib 0.8.4` C 核心）与 Go（官方纯 Go `ta-lib.github.io/go v0.8.4`）共享同一套 TA-Lib `0.8.4` 算法与流式状态机定义，在相同历史窗口与参数下**跨语言数值误差 `<= 1e-12`**：

| 指标 | Python (`TA-Lib 0.8.4`) | Go (`ta-lib.github.io/go v0.8.4`) | 跨语言一致性 |
| --- | --- | --- | --- |
| `SMA` / `EMA` / `MACD` | `stream.SMA` / `EMA` / `MACD` | `SMAOpen` / `EMAOpen` / `MACDOpen` | 完全一致（实测 `<= 1e-12`） |
| `RSI` / `RMA` / `CCI` / `ATR` / `ADX` | `stream.RSI` / `RMA` / `CCI` / `ATR` / `ADX` | `RSIOpen` / `RMAOpen` / `CCIOpen` / `ATROpen` / `ADXOpen` | 完全一致（实测 `<= 1e-12`） |
| `StdDev` / `BOLL` / `STOCH` / `KC` / `SUPERTREND` | 对应 `stream.*`（同参数） | 对应 `*Open`（同参数） | 完全一致（`<= 1e-12`） |
| 通用 `bind_talib` / `BindTALib` | 任意单序列 `talib.stream.*` | 任意单序列 `Core.*Open`（250 个官方指标） | 同参数完全一致（`<= 1e-12`） |
