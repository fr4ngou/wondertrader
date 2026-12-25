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
- **实盘写入禁用（独立 CLI）**：独立 CLI 子命令（`wtgo online`、`exec`、`trader-dump`）仅允许只读观察（`readonly`）或本地仿真（`TraderMocker` / `ExtExecuter`），会显式拒绝 `TraderQMT`、`TraderCTP`、`TraderXTP`、`QmtProxy` 等实盘写柜台模块；由观衡（Guanheng）统一托管调度的 `wtgo gh-online` 则支持 `qmt_counter` `strict` 实盘/柜台模式。
- **观衡 UI 集成**：Go 策略可通过 `strategy.json`（`"runtime": "wtgo"`）挂载至观衡 Web 与 Android，支持独立 CTA 回测及在线只读、本地分账仿真与 `qmt_counter` `strict` 模式运行。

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

---

## 5. 接入观衡（Guanheng Web / Android）回测与在线运行

观衡通过统一的 `wtgo`（Windows 下为 `wtgo.exe`）二进制与内置策略注册表 `wtgo/pkg/registry` 调度 Go 策略，无需为每条策略单独编译可执行文件。

### 5.1 新增并注册 Go 策略

1. **编写策略包**：在 `wtgo/strategies/<your_strategy>/strategy.go` 实现 `cta.Strategy` 接口，并导出构造函数。
2. **注册到内置注册表**：在 `wtgo/pkg/registry/builtins.go` 中登记策略标识 `<name>` 与参数解析/工厂函数。
3. **编写策略清单**：在 `strategies/<id>/strategy.json`（内置示例统一放在 `strategies/wtgo_demos/<id>/strategy.json`）中创建 Schema v2 清单，声明 `"runtime": "wtgo"` 与 `"entrypoint": "<name>"`（示例见 [strategies/wtgo_demos/go_macd_etf/strategy.json](../strategies/wtgo_demos/go_macd_etf/strategy.json) 与 [strategies/wtgo_demos/go_dual_thrust_demo/strategy.json](../strategies/wtgo_demos/go_dual_thrust_demo/strategy.json)）：

```json
{
  "schema_version": 2,
  "id": "go_macd_etf",
  "name": "Go ETF 流式 MACD 趋势策略",
  "version": "1.0.0",
  "engine": "cta",
  "runtime": "wtgo",
  "entrypoint": "macdcross",
  "execution": {
    "multi_instance": true,
    "position_policy": "strict",
    "required_capabilities": ["quote_tick", "history_kline"]
  }
}
```

### 5.2 重新构建二进制与服务启停

Windows 上修改或新增 Go 策略后，按如下顺序重启与构建：

1. 先停止正在运行的观衡与策略实例（避免 `wtgo.exe` 文件占用）。
2. 执行 `scripts\build.cmd wtgo`（需已安装 Go 与 MinGW-w64，输出至 `build/wtgo/wtgo.exe` 并自动生成 `manifest.json` 与执行 `abi-check`）。
3. 重新启动观衡服务（`scripts\start-guanheng-manager.cmd`）。

Linux / macOS 环境可直接运行构建脚本：

```sh
python scripts/project_support/wtgo_build.py
```

### 5.3 回测与在线运行支持范围

- **回测（Backtest）**：
  - `go_dual_thrust_demo` 回测使用内置演示 CSV 数据（`mode: "sample_csv"`），无需本地 DSB 或 `wtpy`；其在线运行模式则使用本地原价 DSB（`mode: "wt_local"`）。
  - `go_macd_etf` 回测与在线运行均使用本地原价 DSB 历史（`mode: "wt_local"`）；`wtgo` 的 `wt_local` 回测仍依赖 `wtpy`（或配置指向已安装 `wtpy` 的 `backtest_python`），因为 `strategies/market_data.py` 使用 `WtDataHelper` 读取 DSB K 线以校验本地数据并生成 `replay-bars.json`。
  - 回测产物统一输出为观衡标准 `guanheng.wtpy-backtest-view.v2` 报告，可在 Web 与 Android 直接查看净值、成交明细与指标曲线。
- **在线运行（Online）**：
  - 支持 `read_only`（只读审计）、`local_paper` / `allocation`（本地分账仿真，含纯 Go 多成员策略组）以及 `qmt_counter` 的 `strict` 模式。

### 5.4 当前版本限制（v1）与运行说明

- **Linux 异步抢占信号兼容**：观衡宿主（`strategies/host/wtgo_runtime.py`）在启动 `wtgo` 子进程时会自动注入 `GODEBUG=asyncpreemptoff=1`，避免 WonderTrader C++ Porter 的信号处理器与 Go 运行时 `SIGURG` 抢占信号冲突。在 Linux 上直接手动运行 `wtgo` CLI 时也建议加上 `GODEBUG=asyncpreemptoff=1`。
- **Windows 优雅停机（`wtgo-stop.json`）**：由于 Windows 不支持 POSIX `SIGTERM`，观衡宿主以 `CREATE_NEW_PROCESS_GROUP` 启动 `wtgo` 子进程，停机时会向运行私有目录写入 `wtgo-stop.json` 停止请求文件并最多等待 35 秒让 `wtgo` 进程完成排空与释放；超时后先发送 `CTRL_BREAK_EVENT`（等待 5 秒），再依次回退到 `terminate`（5 秒）与 `kill`（2 秒）。
- **可写 QMT 在线模式清单校验（`build/wtgo/manifest.json`）**：在 `qmt_counter` / `strict` 可写在线模式下，宿主启动 `wtgo` 前会强制校验 `build/wtgo/manifest.json`（`schema == 1`、`wtpy_abi_revision == 12`、`sha256` 与实际二进制摘要一致，且所有策略 `entrypoint` 已登记）；缺失或不匹配将阻断启动。此外，IPC 令牌通过子进程环境变量 `GUANHENG_WTGO_IPC_TOKEN` 传递，不会写入 `gh-wtgo-online.json`（POSIX 下该文件权限设为 `0o600`）。
- **不支持混合策略组**：同一策略组内不允许混合 Python（`wtpy`）与 Go（`wtgo`）成员，须为纯 Go 多成员组。
- **不支持 Go 联合回测**：多成员联合回测（`joint_cta`）暂不接受 Go 策略，请使用单策略 CTA 回测。
