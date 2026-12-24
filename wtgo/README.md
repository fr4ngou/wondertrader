# Go 版 `wtpy` CLI 策略宿主与工具集

独立 Go 模块（`wondertrader/wtgo`，Go `1.25.0+`），通过 CGO 薄动态桥调用原生 WonderTrader **全量 ABI 12** 运行库（`libWtBtPorter.so`、`libWtPorter.so`、`libWtDtHelper.so`、`libWtMsgQue.so`、`libWtDtServo.so`、`libWtDtPorter.so`、`libWtExecMon.so`、`libTraderDumper.so`），完整覆盖 CTA / HFT / SEL 回测与在线只读/本地仿真、官方纯 Go `ta-lib.github.io/go v0.8.4` 同步流式指标链、清盘绩效报告、数据/消息/采集/执行/账户转储工具及离线研究工具（参数网格与 GA 优化、主力换月、CSV/Mock 数据入 DSB）。

- **策略与指标开发文档**：完整编写教程见 [Go 策略开发与 CLI 运行指南](../docs/go-strategy-guide.md) 与 [CTA 有状态指标链指南（Python & Go）](../docs/cta-indicator-guide.md)
- **保护边界**：不修改 `src/`、`proto/` 及现有 Python 策略链；不包含观衡 Web/Mobile 界面集成；**禁止**在在线宿主、`exec` 与 `trader-dump` 中挂载实盘写交易柜台（拒绝 `TraderQMT`/`TraderCTP`/`TraderXTP`/`QmtProxy`）。
- **CTA `OnCalculate` 写队列语义**：`SetTargetPosition` 与 `Enter*/Exit*` 共用同一条 FIFO 队列，**不合并、不重排**；回调返回 `nil` 后在同一 `cbCalc` 内逐条提交；回调内读 `GetPosition` 与 `SetTargetPosition` 的 `MinLots` 增量校验均仅见 WT 已提交仓位、不见本轮暂存；回调返回 error 或 panic 时整队列丢弃；提交中途任一条报错会短路跳过后续项，已提交前缀无法回滚；`ModeOnlineReadOnly` 下按 FIFO 拦截并写入 `audit_signals.jsonl`。
- **功能对照清单**：见 [FEATURE_PARITY.md](FEATURE_PARITY.md)（逐项覆盖锁定版 `wtpy 0.9.9.3` 全部模块）
- **第三方许可声明**：见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)（`ta-lib.github.io/go@v0.8.4` 为 **BSD-3-Clause** 纯 Go 零依赖实现，仅在 `internal/talibind` 引用，不向策略包 `pkg/indicator` 泄露类型）

## 目录结构

- `cmd/wtgo/`：统一 CLI 入口（`main.go`、`extra_cmds.go`、`research_cmds.go`）
- `pkg/cta/`、`pkg/hft/`、`pkg/sel/`：面向策略作者的公开接口（回测与在线共用）
- `pkg/indicator/`：按序列显式绑定（`RegisterSeries` / `SeriesHandle`）的同步单根指标链（零第三方类型泄露；内置 15 个强类型指标 + 通用 `BindTALib`/`BindTALibWithPrice` 覆盖 250 个官方 TA-Lib 0.8.4 流式指标 + `BindCustom` 扩展口；先绑定后预热、去重、迟到线丢弃、缺线单次补查后跳过、换标的隔离、显式 `Ready`）
- `internal/talibind/`：封装官方纯 Go `ta-lib.github.io/go v0.8.4`（`*Open`/`Update` O(1) 流式状态机 + `ta-lib.github.io/go/abstract` 通用反射绑定，与 Python `TA-Lib 0.8.4` 同源算法、数值误差 `<= 1e-12`）
- `internal/porter/`：ABI 12 动态桥（`cbridge.h`、`cbridge_unix.c`、`cbridge_win.c`、`cbridge_cgo.go`、`cbridge_stub.go`、`fake_backend.go`）
- `internal/host/`：CTA / HFT / SEL 回测与在线宿主、空调度非零退出守卫、只读审计拦截、心跳与停止控制
- `internal/tools/`：`WtDtHelper` / `WtMsgQue` / `WtDtServo` / `WtDtPorter` / `WtExecMon` / `TraderDumper` 跨平台动态桥（`tools.go` `LibFileName`、`tools_cgo.go`、`tools_linux.c`、`tools_win.c`、`tools_stub.go`、`tools_test.go`）
- `internal/report/`：`WtBtAnalyst` CLI 等价绩效报告（`report.json` + `report.md`）
- `internal/optimizer/`：并行网格搜索与确定性精英遗传算法优化器（拉起隔离 `wtgo` 子进程并用 `internal/report` 评分）
- `internal/hotpicker/`：主力/次主力换月规则计算（确认天数与防回滚，输出 `hots.json`/`seconds.json`）
- `internal/datahelper/`：离线 `Provider` 接口（`CSVProvider`、`MockProvider`）与 DSB 导出
- `internal/parity/` & `internal/abi/`：CSV 逐行对照与 ABI 12 五大结构体校验
- `strategies/{signallab,dualthrust,macdcross,hftdemo,seldemo,probe}/`：内置对照与验证策略

## CLI 子命令速览

```sh
wtgo abi-check    --runtime <runtime-dir>
wtgo backtest     --runtime <runtime-dir> --config <spec.json> --out <out-dir>
wtgo compare      --go-out <go-out> --wtpy-out <wtpy-out> [--tol 1e-6] [--require-trades]
wtgo online       --runtime <runtime-dir> --config <spec.json> --out <out-dir> [--mode readonly|sim]
wtgo stop         --out <out-dir> [--reason cli_stop]
wtgo hft-backtest --runtime <runtime-dir> --config <hft-spec.json> --out <out-dir>
wtgo hft-online   --runtime <runtime-dir> --config <hft-spec.json> --out <out-dir> [--mode readonly|sim]
wtgo sel-backtest --runtime <runtime-dir> --config <sel-spec.json> --out <out-dir>
wtgo sel-online   --runtime <runtime-dir> --config <sel-spec.json> --out <out-dir> [--mode readonly|sim]
wtgo report       --strategy-dir <strat-out> --out <report-dir> [--capital 100000]
wtgo data         <read-bars|read-ticks|read-ordque|read-orddtl|read-trans|read-dmb-bars|read-dmb-ticks|dump-bars|dump-ticks|trans-csv|resample> --runtime <runtime-dir> ...
wtgo mq           --runtime <runtime-dir> --url <ipc://...> --topic <topic> --payload <msg>
wtgo servo        --runtime <runtime-dir> [--config <dtservo.json> --log <logcfg.yaml> --code <code> --kind bars|ticks --mode count|range|date --period d1 --count 5 --begin <ts> --end <ts> --date <yyyymmdd>]
wtgo dt-porter    --runtime <runtime-dir> --config <dtcfg.json> --log <logcfg.yaml> [--parser-id ext_parser_dt --dumper-id ext_dumper_dt --ticks <ticks.json>]
wtgo exec         --runtime <runtime-dir> [--config <config.json> --log logcfgexec.yaml --positions '{"SSE.ETF.510300":100}']
wtgo trader-dump  --runtime <runtime-dir> --config <tdcfg.json> --log <logcfg.yaml> [--wait-ms 500]
wtgo optimize     --mode grid|ga --config <opt-spec.json>
wtgo hotpick      --input <stats.json> --out <hot-out> [--confirm-days 1 --use-hold=true]
wtgo fetch        --runtime <runtime-dir> --provider mock|csv [--input <csv>] --code <code> --period d1 --count 30 --out <out.dsb>
```

> 注：`data resample --session` 参数在原生 `WtDtHelper::resample_bars` 中要求传入单条 session 配置的 JSON 对象字符串（含 `offset`、`auction`、`sections`），而非 session ID。
>
> 注：在线模式（`online` / `hft-online` / `sel-online`）的 `max_run_seconds` 在未设置或 `<= 0` 时，CTA 宿主默认 `2` 秒、`hft-online` / `sel-online` 默认 `1` 秒后安全退出；长期运行请显式设置较大的正整数 `max_run_seconds` 并配合 `wtgo stop`（`stop-request.json`）或 `SIGINT`/`SIGTERM` 控制。

## 已验证与未验证边界

- **已实测平台**：
  - **Linux x86_64（Docker `linux/amd64`，`python:3.11-slim-bookworm`，Go `1.25.8`，GCC `12.2.0`）**：全量 ABI 12 运行包，涵盖：
    - CTA M1/M2（5 组 parity、无未来线、缺线补查、切片深拷贝、错误/panic 阻断、缺 DSB 非零退出、在线只读/仿真、`ExtDataLoader`）
    - 官方纯 Go `ta-lib.github.io/go v0.8.4` 流式指标链（15 个内置强类型指标 + `BindTALib` 通用流式口；250k 根 K 线 ΔHeap ≈ 1.1 KB；与 Python `TA-Lib 0.8.4` 数值偏差 `<= 1e-12`；`macdcross` 真实非空成交）
    - HFT 真实逐笔 `CFFEX.IF.HOT_tick_20210104.dsb`（27,953 tick、1,316 entrust、2,631 orders、757 笔成交与 `wtpy` 完全一致）
    - HFT L2 DSB 读写与真实 `WtBtPorter` `mode="wtp"` 回放（`his/{ticks,queue,orders,trans}`：`ticks=3 ordque=3 orddtl=3 trans=3`）
    - SEL 双标的日内 `m5`（`calcs=48 targets=96 trades=37` 与 `wtpy` 完全一致）
    - 在线 `hft-online`（`readonly` `init=1 chnl_ready=0`, `sim` `init=1 chnl_ready=1`）与 `sel-online`（`engine_init=1`）
    - `report`、`data`（`read-ticks=27955`、`dump-bars`、`dump-ticks`、`trans-csv`、`resample count=16`）、`mq`（`hello_wt_go`）、`servo`（`bars count=5/range=48/date=48`）
    - `dt-porter`（`allday: true`、`ExtParser` `pushed=2 parser_evts=2`）、`exec`（`TraderMocker` `positions=1 committed=True`）、`trader-dump`（`TraderMocker` `accounts=2`）
    - `fetch`（`mock -> DSB -> read-bars count=20`）、`hotpick`、`optimize`（`grid count=2`、`ga count=4`）
  - **macOS `darwin/arm64`**：纯 Go 单元测试（含 `-race`，250k 根 K 线 ΔHeap=-23,360 B）。
- **尚未验证/排除项**：
  - **Windows x64**：`cbridge_win.c`、`tools_win.c` 与 `tools_cgo.go`（覆盖 `WtBtPorter.dll`/`WtPorter.dll` 及全部 6 个工具 DLL）均已实现，并通过 `GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go vet/build` 及 `gcc -fsyntax-only -Wall -Wextra -Werror` 语法检查（未安装 `x86_64-w64-mingw32-gcc`）；真实 Windows x64 `CGO_ENABLED=1` 链接与 `.dll` 运行时实测仍标为 `缺原生环境`。
  - **外部联网数据源连接器（`Baostock`/`Tushare`/`RqData`/`TqSdk`/`MySQL`）**：**未实现相应在线连接器**，当前 `internal/datahelper` 仅实现并测试离线 `mock` 与 `csv` provider（及 `Provider` 接口）。
  - **实盘柜台 / 闭源厂商 SDK**：`ContractLoader`（`CTPLoader`/`CTPOptLoader`）与实盘 `TraderDumper` 需外部柜台账号与闭源 SDK，标为 `缺外部账号/闭源SDK`。
  - **细分子模式**：`data read-dmb-bars/ticks` 与 `servo --kind ticks` 已桥接编译，尚未造 DMB/伺服 tick 专用夹具实测。
  - **观衡 Web / Mobile UI**：用户明确排除（`仅UI无CLI等价物`）。
- **关键已知上游行为说明**：
  - **CTA `DualThrust` T+1**：WT `CtaMocker::stra_exit_long` 在收盘线绕过 `_frozen` 校验而 `stra_set_position` 无条件校验；因此 `DualThrust` 对照在 **T+0** 完成，T+1 ETF 对照在 `SignalObserver`（两侧均为 `set_position`）完成。
  - **HFT L2 目录名与游标**：原生 `WtBtDtReader.cpp` 读取 `his/queue/` 与 `his/orders/`（非 `his/ordque/` / `his/orddtl/`）；`HisDataReplayer` 对 tick 游标停在 `_cursor == _count`（回放 `N-1` 条 tick），L2 队列/逐笔委托/成交可全部投递。
  - **SEL 在线原生 `WtSelEngine` 缺陷（不改 `src/`）**：`src/WtCore/WtSelEngine.cpp` 与 `WtSelEngine.h` 存在 4 处上游缺陷：① 第 58–62 行 `on_init()` 仅触发 `EVENT_ENGINE_INIT`，不调用 `ctx->on_init()`（故 `ExpSelContext::on_init()` 在线永不触发）；② 第 312、394–400 行与 `SelStraBaseCtx.cpp:29-48` 存在 ID 错位（`_ctx_map` 以 `3000+` 为键，`on_minute_end()` 却查 `1+`），`ctx->on_schedule()` 永不可达；③ 第 313–316 行未 join/detach 的 `StdThread` 析构时调用 `std::terminate()`（`SIGABRT`）；④ 第 385–397 行未初始化 `TaskInfo::_last_exe_time`，命中分钟线时随机 `SIGABRT` 或静默跳过。`verify_go_full.py` 已对 Go 与 `wtpy` 同条件对照复现该上游边界，Go 自身回调分发与只读拦截由 `TestOnlineHFTAndSELGuards` 验证。
  - **SEL `TPT_Minute` + `offset==0`（回测）**：WT `HisDataReplayer::run_by_tasks` 在 `offset==0` 跨日时不推进 `_cur_date` 会死循环，故 `verify_go_full.py` 使用单日日内 `m5` 窗口（`09:30–14:55`）验证 37 笔非空成交与 `wtpy` 完全一致。
  - **真实市场 DSB 说明**：仓库内 `dist/storage/bin/ticks/CFFEX.IF.HOT_tick_20210104.dsb` 用于 HFT 真实逐笔对照（757 笔成交完全一致）；K 线回测与 L2 测试使用 `WtDtHelper` 生成的合成夹具。

## 可复现验证命令

### 1. macOS / Linux 纯 Go 单元测试（含竞态检测）
```sh
cd wtgo
go vet ./...
go test -count=1 -v -race ./...
```

### 2. Docker `linux/amd64` 全量回归（M1 + HFT/L2/SEL + 工具链 + G1 研究工具）
注：挂载宿主 `GOMODCACHE` 可复用已下载的 `ta-lib.github.io/go@v0.8.4`。
```sh
docker run --rm --platform linux/amd64 \
  -v "$WORKTREE:/work" \
  -v "$MAIN_REPO/dist:/dist:ro" \
  -v "$HOME/go/pkg/mod:/go/pkg/mod:ro" \
  -e GOPATH=/go -e GOPROXY=off \
  -e WT_NATIVE_RUNTIME=/work/build/wt-native-abi12/runtime \
  -e LD_LIBRARY_PATH=/work/build/wt-native-abi12/runtime \
  -w /work \
  wt-go-cta-dev:bookworm-amd64 \
  bash -c '
    set -euo pipefail
    export PATH="/usr/local/go/bin:$PATH"
    /opt/wtpy-venv/bin/pip install --no-deps --no-index -q /work/build/wt-native-abi12/wheels/wtpy-0.9.9.3+gh.44a624887e539445-*.whl
    cd /work/wtgo
    go vet ./...
    CGO_ENABLED=1 go test -vet=off -count=1 -v -race ./...
    CGO_ENABLED=1 go build -buildvcs=false -o /tmp/wtgo ./cmd/wtgo
    cd /work
    /opt/wtpy-venv/bin/python tests/integration/go_cta/verify_go_cta_m1.py \
      --go-bin /tmp/wtgo --runtime /work/build/wt-native-abi12/runtime --work-dir /tmp/verify-m1
    /opt/wtpy-venv/bin/python tests/integration/go_cta/verify_go_full.py \
      --go-bin /tmp/wtgo --runtime /work/build/wt-native-abi12/runtime --dist-dir /dist --work-dir /tmp/verify-full
  '
```
