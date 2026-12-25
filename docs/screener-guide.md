# 选股器指南（Python & Go）

`screener`（选股器）将**选股计算逻辑**与**数据来源**彻底解耦：同一份选股器既可以在 **CTA / SEL / HFT 策略回调**里直接传入 `ctx` 使用（回测与实盘通用），也可以在**盘后**复用公共 `wtdtservo` 模块（自动读取本地 DSB + `adjfactors.json`）直接全市场扫描。

---

## 1. 统一接口设计

| 维度 | Go（`wtgo/pkg/screener`） | Python（`strategies/screener`） |
| --- | --- | --- |
| 统一上下文接口 | `BarContext`（`GetBars` + `GetDate`） | `BarContext` Protocol（`stra_get_bars` + `stra_get_date`） |
| 选股器接口与元信息 | `screener.Screener` / `screener.Info` | `Screener` Protocol / `list_screeners()` |
| 策略内直传 | `cta.Context` / `sel.Context` / `hft.Context`（零包装） | `GuardedCtaContext` / `SelContext` / `HftContext`（零包装） |
| 盘后公共适配器 | `wtgo/pkg/wtdtservo`：`wtdtservo.New(...)` | `strategies/wtdtservo.py`：`WtDtServoContext(...)` |
| 单测内存适配器 | `wtdtservo.StaticContext` | `MemoryBarContext` |
| 合约列表加载 | `wtdtservo.LoadUniverseFromContracts(...)` | `load_universe(...)` |
| 内置选股器 | `turtle_trade`、`rps_breakout`、`ma_volume`、`high_tight_flag`、`limit_up_shakeout`、`uptrend_limit_down` | 同左（名称与文件名一一对应） |
| 组合调用 | `screener.RunPipeline([]string{"rps_breakout", "turtle_trade"}, ...)` | `run_pipeline(["rps_breakout", "turtle_trade"], ...)` |
| 默认复权口径 | `hfq`（自动追加 `+`，无未来函数） | `hfq`（自动追加 `+`，无未来函数） |

---

## 2. 内置选股器

所有内置选股器与 `sngyai/Sequoia-X` 同名对齐，每个算法独立成文件（Go：`wtgo/pkg/screener/<name>.go`，Python：`strategies/screener/<name>.py`）。

| 名称 | 规则摘要 | 主要参数与默认值 |
| --- | --- | --- |
| `turtle_trade` | **海龟突破**（20日新高 + 成交额过亿 + 阳线防诱多；本实现按成交额排序，无成交额时按成交量排序）：突破前 `window` 日最高价 + 成交额达标 + 实体真阳线 | `window=20`, `min_turnover=1e8` |
| `rps_breakout` | **欧奈尔 RPS 相对强度突破**：过去 `period` 根涨幅横截面百分位 RPS 达标 + 接近阶段高点 | `period=120`, `threshold=90`, `near_high_ratio=0.90` |
| `ma_volume` | **均线+放量突破**：收盘站上均线 + 阳线 + 放量突破前期均量 | `ma_window=20`, `vol_window=5`, `vol_mult=1.5` |
| `high_tight_flag` | **高而窄的旗形整理突破**：强动量 + 极度收敛 + 高位抗跌 + 当日缩量 | `momentum_window=40`, `consolidation_window=10`, `vol_window=20`, `min_momentum_ratio=1.6`, `max_consolidation_ratio=1.15`, `min_high_level_ratio=0.8`, `max_vol_ratio=0.6` |
| `limit_up_shakeout` | **涨停洗盘回踩确认**：昨日涨停 + 今日放量收阴 + 最低价不破昨收 | `limit_up_ratio=1.095`, `vol_mult=2.0` |
| `uptrend_limit_down` | **上升趋势中的跌停反包**：昨日短期均线>长期均线 + 今日放量跌停 | `short_ma=20`, `long_ma=60`, `vol_window=20`, `limit_down_ratio=0.905`, `vol_mult=2.0` |

---

## 3. Go 使用示例

### 在策略回调中直接调用

```go
import "wondertrader/wtgo/pkg/screener"

// OnSessionBegin / OnSchedule / OnCalculate 中直接传 ctx（零改动 cta/sel/hft 接口）
picks, err := screener.RunPipeline(
    []string{"rps_breakout", "turtle_trade"},
    ctx,
    s.cfg.Universe,
    screener.Options{
        Period:            "d1",
        Adjust:            "hfq",
        TopN:              5,
        ExcludeCurrentDay: true, // 盘中避免使用未闭合当日日线
    },
)
```

### 盘后 CLI 全市场扫描（基于 `WtDtServo`）

```sh
# 查看已注册选股器
wtgo screen --list --json

# 盘后扫描（复用本地 DSB + adjfactors.json）
wtgo screen \
  --screeners rps_breakout,turtle_trade \
  --runtime build/wt-native/runtime \
  --config dtservo.json \
  --contracts contracts.json \
  --date 20261225 \
  --period d1 \
  --adjust hfq \
  --top 10 \
  --json
```

### 自定义 Go 选股器

```go
type myScreener struct{}

func (myScreener) Name() string        { return "my_rule" }
func (myScreener) Description() string { return "自定义选股规则" }
func (myScreener) Screen(ctx screener.BarContext, universe []string, opts screener.Options) ([]screener.Pick, error) {
    // 内部统一使用 screener.FetchBars(ctx, code, 30, opts)
    ...
}

func init() {
    screener.MustRegister(myScreener{})
}
```

---

## 4. Python 使用示例

### 在策略回调中直接调用

```python
from strategies import screener

# 在 on_session_begin / on_schedule / on_calculate 中直接传 context
picks = screener.run_pipeline(
    ["rps_breakout", "turtle_trade"],
    context,
    self.universe,
    period="d1",
    adjust="hfq",
    top_n=5,
    exclude_current_day=True,
)
```

### 盘后 CLI 全市场扫描（基于 `WtDtServo`）

```sh
# 查看已注册选股器
python -m strategies.screener --list --json

# 盘后扫描（需使用已安装 wtpy 的环境）
python -m strategies.screener \
  --screeners rps_breakout,turtle_trade \
  --storage /path/to/storage/history \
  --adjfactor /path/to/storage/adjfactors.json \
  --commodities /path/to/commodities.json \
  --contracts /path/to/contracts.json \
  --sessions /path/to/sessions.json \
  --date 20261225 \
  --top 10 \
  --json
```

### 自定义 Python 选股器

```python
from strategies.screener import BarContext, Pick, fetch_bars, register

class MyRule:
    name = "my_rule"
    description = "自定义选股规则"

    def screen(self, ctx: BarContext, universe, *, period="d1", adjust="hfq", exclude_current_day=False, params=None):
        picks = []
        for code in universe:
            bars = fetch_bars(ctx, code, 30, period=period, adjust=adjust, exclude_current_day=exclude_current_day)
            if len(bars) >= 30 and bars[-1]["close"] > bars[-2]["close"]:
                picks.append(Pick(code=code, score=float(bars[-1]["close"]), reason="close>prev_close"))
        return picks

register(MyRule())
```

---

## 5. 注意事项

- **复权口径**：算选股信号统一默认使用后复权（`hfq` / `+`），避免除权缺口且无未来函数；实际下单与撮合仍使用不复权原代码。
- **调用频率**：全市场 5000+ 只扫描建议放在盘后 CLI、`OnSessionBegin` 或 `SEL` 定时回调中执行，避免在分钟级 `OnCalculate` 中反复全市场扫描。
- **依赖**：`WtDtServo` 需要全量原生构建产物（`.\scripts\build.cmd` 或 `.\scripts\build.cmd native`，精简版 `native-core` 不含 `WtDtServo`）。
