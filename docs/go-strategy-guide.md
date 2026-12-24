# Go 策略开发与 CLI 运行指南

本文对应 Python 版 [ETF CTA 策略开发与观衡接入](etf-cta-strategy-guide.md)，说明如何在独立 Go 模块 `wondertrader/wtgo`（`wtgo/`）中编写策略、接入有界同步指标链，并通过 `wtgo` 运行原生 ABI 12 回测、在线只读/本地仿真及 `wtpy` 对照。

- 有状态指标库完整说明（Python & Go）：[CTA 有状态指标链指南](cta-indicator-guide.md)
- 模块总览与验证命令：[wtgo/README.md](../wtgo/README.md)
- 功能覆盖清单：[wtgo/FEATURE_PARITY.md](../wtgo/FEATURE_PARITY.md)
- 第三方许可声明（`ta-lib.github.io/go v0.8.4` BSD-3-Clause 纯 Go 隔离边界）：[wtgo/THIRD_PARTY_NOTICES.md](../wtgo/THIRD_PARTY_NOTICES.md)

---

## 1. 适用范围与安全边界

- **共用策略代码**：策略实现 `cta.Strategy`（或 `hft.Strategy`、`sel.Strategy`），同一份 Go 代码通过 CGO 薄动态桥运行在原生 `WtBtPorter`（回测）与 `WtPorter`（在线）上。
- **平台支持**：已实测运行环境为 **Linux x86_64**（ABI 12 全量运行包）与 **macOS `darwin/arm64`**（纯 Go 单元测试）；Windows x64 仅完成 `.dll` 桥接代码的交叉编译与 C 语法检查，尚未在 Windows 实机上认证或运行（与 [wtgo/README.md](../wtgo/README.md) 及 [wtgo/FEATURE_PARITY.md](../wtgo/FEATURE_PARITY.md) 口径一致）。
- **实盘写入禁用**：在线宿主、`exec` 与 `trader-dump` 仅允许只读观察（`readonly`）或本地仿真（`TraderMocker` / `ExtExecuter`），会显式拒绝 `TraderQMT`、`TraderCTP`、`TraderXTP`、`QmtProxy` 等实盘写柜台模块。
- **不包含观衡 UI**：Go 宿主定位为 CLI 运行与离线验证，不接观衡 Web/Mobile 界面。

---

## 2. 编写 Go CTA 策略

在 `wtgo/strategies/<your_strategy>/strategy.go` 新建策略包，只依赖 `wondertrader/wtgo/pkg/cta` 与 `wondertrader/wtgo/pkg/indicator`（**禁止**直接引入 `internal/talibind` 或 `ta-lib.github.io/go`）。

### 2.1 `cta.Strategy` 生命周期与数据所有权

必须实现 `cta.Strategy` 全部 6 个方法（如需逐笔或条件单回调，可选实现 `cta.TickAwareStrategy` 或 `cta.CondTriggerAwareStrategy`）：

| 方法 | 时机与说明 |
| --- | --- |
| `Name() string` | 返回策略实例名（对应输出目录名） |
| `OnInit(ctx cta.Context) error` | 初始化登记主周期 `ctx.RegisterMainBars(code, period, barCnt)`、绑定并预热指标、注册图表指标线 |
| `OnSessionBegin(ctx cta.Context, tradingDate uint32) error` | 交易日开始 |
| `OnBar(ctx cta.Context, key cta.SeriesKey, bar cta.Bar) error` | 闭合 K 线回调（已深拷贝脱离 C++ 内存，可安全持有） |
| `OnCalculate(ctx cta.Context, curDate, curTime uint32) error` | 主周期调度计算与提交委托意图（见下方 FIFO 语义） |
| `OnSessionEnd(ctx cta.Context, tradingDate uint32) error` | 交易日结束（**不要**在此重置连续指标） |

> 宿主已对 `GetBars`、`GetTicks` 返回的切片与回调中的 `Bar`/`Tick` 完成深拷贝，策略可以安全跨回调保留数据。

### 2.2 `OnCalculate` 受控 FIFO 写队列语义

所有仓位写操作（`SetTargetPosition`、`EnterLong`、`ExitLong`、`EnterShort`、`ExitShort`）只能在 `OnCalculate` 内调用，且共享同一条受控 FIFO 队列：

1. **不合并、不重排**：按策略调用顺序入队；`OnCalculate` 返回 `nil` 后，宿主在同一次 WT `cbCalc` 调度内逐条提交。
2. **回调内读取见已提交状态**：`OnCalculate` 内调用 `GetPosition` 以及 `SetTargetPosition` 的 `MinLots` 增量校验，看到的是 WT 当前已提交仓位，**看不到**本轮尚未刷出的暂存指令。
3. **错误与 panic 整队丢弃**：回调返回 error 或发生 panic 时，本轮队列整批丢弃，宿主停止后续策略计算与目标提交（仍保留结束事件收尾），并返回非零退出码。
4. **提交短路**：刷新阶段若中途某条提交报错，会立即跳过队列剩余项；已经提交到 WT 的前缀操作无法回滚。
5. **只读模式拦截**：`ModeOnlineReadOnly` 下不调原生写接口，改为按 FIFO 顺序写入 `audit_signals.jsonl` 审计日志。

### 2.3 完整 CTA 策略示例（结合 `pkg/indicator`）

下面示例使用 `BOLL` + `RSI` + `SuperTrend` 组合判断突破，参考内置 [wtgo/strategies/macdcross/strategy.go](../wtgo/strategies/macdcross/strategy.go)。完整 15 个内置指标与 `BindCustom` 用法见 [CTA 有状态指标链指南](cta-indicator-guide.md)。

```go
package bollrsi

import (
	"fmt"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/indicator"
)

type Config struct {
	Name   string
	Code   string
	Period string
	BarCnt uint32
	Lot    float64
}

type Strategy struct {
	cfg   Config
	key   cta.SeriesKey
	chain *indicator.Chain
}

func New(cfg Config) (*Strategy, error) {
	if cfg.Name == "" {
		cfg.Name = "boll_rsi"
	}
	if cfg.Period == "" {
		cfg.Period = "m5"
	}
	if cfg.BarCnt == 0 {
		cfg.BarCnt = 60
	}
	if cfg.Lot <= 0 {
		cfg.Lot = 100
	}
	key, err := cta.MakeSeriesKey(cfg.Code, cfg.Period)
	if err != nil {
		return nil, err
	}

	ch := indicator.NewChain()
	h, err := ch.RegisterSeriesKey(key) // 严格按 (标的, 周期, 复权) 显式绑定
	if err != nil {
		return nil, err
	}
	if err := h.BindBOLL("boll", 20, 2.0); err != nil {
		return nil, err
	}
	if err := h.BindRSI("rsi14", 14); err != nil {
		return nil, err
	}
	if err := h.BindSuperTrend("st", 10, 3.0); err != nil {
		return nil, err
	}
	return &Strategy{cfg: cfg, key: key, chain: ch}, nil
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) OnInit(ctx cta.Context) error {
	bars, err := ctx.RegisterMainBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	// Warmup 会冻结指标定义并同步回放历史闭合 K 线
	if _, _, err := s.chain.Warmup(s.key, bars); err != nil {
		return err
	}
	ctx.SetChartKline(s.key.WTCode(), s.key.Period)
	ctx.RegisterIndex("BOLL", 0)
	ctx.RegisterIndexLine("BOLL", "MID", 0)
	return nil
}

func (s *Strategy) OnSessionBegin(cta.Context, uint32) error { return nil }
func (s *Strategy) OnSessionEnd(cta.Context, uint32) error   { return nil }

func (s *Strategy) OnBar(_ cta.Context, key cta.SeriesKey, bar cta.Bar) error {
	if key != s.key {
		return nil
	}
	_, _, err := s.chain.OnBar(key, bar)
	return err
}

func (s *Strategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	// 缺线时最多本地补查一次 GetBars，仍缺则返回 StatusSkippedMissing
	snap, st, err := s.chain.EnsureBarAndSnapshot(ctx, s.key, curDate, curTime)
	if err != nil {
		return err
	}
	if st == indicator.StatusSkippedMissing || !snap.Ready() {
		return nil
	}

	boll := snap.BOLL["boll"]
	rsi := snap.Values["rsi14"].Value
	trend := snap.SuperTrend["st"]
	ctx.SetIndexValue("BOLL", "MID", boll.Middle)

	target := 0.0
	tag := "flat"
	if snap.Bar.Close > boll.Middle && rsi < 70 && trend.Direction > 0 {
		target = s.cfg.Lot
		tag = "long_breakout"
	}
	ctx.Log(cta.LogDebug, fmt.Sprintf("t=%d close=%.3f mid=%.3f rsi=%.2f dir=%d target=%.0f",
		snap.CloseTime, snap.Bar.Close, boll.Middle, rsi, trend.Direction, target))
	return ctx.SetTargetPosition(s.key.WTCode(), target, tag)
}
```

---

## 3. HFT 与 SEL 策略接口速览

- **HFT（[wtgo/pkg/hft/types.go](../wtgo/pkg/hft/types.go)）**：
  实现 `hft.Strategy`（`OnInit`、`OnSessionBegin/End`、`OnTick`、`OnBar`、`OnChannelReady/Lost`、`OnEntrust`、`OnOrder`、`OnTrade`），可选实现 `hft.L2Strategy`（`OnOrdQue`/`OnOrdDtl`/`OnTrans`）与 `hft.PositionAwareStrategy`（`OnPosition`）。下单通过 `ctx.Buy`/`Sell`/`Cancel`/`CancelAll`。参考 [wtgo/strategies/hftdemo/strategy.go](../wtgo/strategies/hftdemo/strategy.go)。
- **SEL（[wtgo/pkg/sel/types.go](../wtgo/pkg/sel/types.go)）**：
  实现 `sel.Strategy`（`OnInit`、`OnSessionBegin/End`、`OnBar`、`OnTick`、`OnCalculate`），通过 `ctx.SetPosition(code, qty, tag)` 调整截面组合目标。参考 [wtgo/strategies/seldemo/strategy.go](../wtgo/strategies/seldemo/strategy.go)。
  > 已知上游限制（未改 `src/`）：回测 `TPT_Minute` + `offset==0` 跨日会死循环（请使用单日日内窗口）；在线 `WtSelEngine` 存在上游缺陷（见 [wtgo/README.md](../wtgo/README.md) 与 [wtgo/FEATURE_PARITY.md](../wtgo/FEATURE_PARITY.md) C2）。

---

## 4. 注册到 `wtgo` 并运行回测、在线仿真与对照

### 4.1 接入 CLI

在 [wtgo/cmd/wtgo/main.go](../wtgo/cmd/wtgo/main.go) 的 `buildStrategy(spec runSpec)` `switch spec.Strategy` 中添加分支：

```go
case "bollrsi":
    s, err := bollrsi.New(bollrsi.Config{
        Name:   spec.StrategyName,
        Code:   spec.Code,
        Period: spec.Period,
        BarCnt: spec.BarCnt,
        Lot:    spec.Lot,
    })
    return s, nil, err
```

如需在 `spec.json` 传递自定义策略参数，在 `runSpec` 结构体中新增对应 JSON 字段即可。

### 4.2 构建与校验 ABI

在 Linux `amd64`（含 ABI 12 运行包）环境中执行：

```sh
cd wtgo
go vet ./...
CGO_ENABLED=1 go test -vet=off -count=1 -race ./...
CGO_ENABLED=1 go build -buildvcs=false -o /tmp/wtgo ./cmd/wtgo

/tmp/wtgo abi-check --runtime /path/to/wt-native-abi12/runtime
```

### 4.3 运行回测、报告与 `wtpy` 对照

准备 `spec.json`（示例，路径按实际环境替换）：

```json
{
  "strategy": "macdcross",
  "strategy_name": "macd_demo",
  "code": "SSE.ETF.510300",
  "period": "m5",
  "bar_cnt": 60,
  "fast": 5,
  "slow": 12,
  "signal": 4,
  "sma_win": 5,
  "ema_win": 5,
  "lot": 100,
  "storage_dir": "/path/to/storage",
  "commodity_file": "/path/to/common/commodities.json",
  "contract_file": "/path/to/common/contracts.json",
  "session_file": "/path/to/common/sessions.json",
  "holiday_file": "/path/to/common/holidays.json",
  "fees_file": "/path/to/common/fees.json",
  "stime": 202401020930,
  "etime": 202401031500
}
```

```sh
# 1) 回测（缺少 DSB 或无有效调度时返回非零退出码）
/tmp/wtgo backtest --runtime "$RUNTIME" --config spec.json --out /tmp/go_out

# 2) 生成清盘绩效报告（report.json + report.md）
/tmp/wtgo report --strategy-dir /tmp/go_out/macd_demo --out /tmp/report_out --capital 100000

# 3) 与 wtpy 回测结果逐行对照
/tmp/wtgo compare --go-out /tmp/go_out/macd_demo --wtpy-out /tmp/wtpy_out/macd_demo --require-trades

# 4) 在线只读 / 本地仿真与优雅停止
#    注：max_run_seconds <= 0 时，online 默认 2 秒、hft-online / sel-online 默认 1 秒后安全退出；
#    长时运行请显式设置正整数 max_run_seconds 并配合 wtgo stop 或 SIGINT/SIGTERM 停止。
/tmp/wtgo online --runtime "$RUNTIME" --config online_spec.json --out /tmp/online_out --mode readonly
/tmp/wtgo online --runtime "$RUNTIME" --config online_spec.json --out /tmp/online_out --mode sim
/tmp/wtgo stop --out /tmp/online_out --reason manual_stop
```

完整离线验证脚本见 [tests/integration/go_cta/verify_go_cta_m1.py](../tests/integration/go_cta/verify_go_cta_m1.py) 与 [tests/integration/go_cta/verify_go_full.py](../tests/integration/go_cta/verify_go_full.py)。
