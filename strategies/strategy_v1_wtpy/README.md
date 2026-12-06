# wtpy 的 QMT 历史回测

日常八 ETF 回测在运行包设置中填写 `backtest_start`、`backtest_end`，运行 `Backtest.cmd`。策略通过 `stra_get_bars` 读取 WT 模拟时钟下已闭合的原价与等比前复权日线，使用 WT 模拟账户并向观衡归档结果。此入口无需 `input.json`。见[按日期启动八 ETF 回测](../../docs/runbooks/windows-packaging.md#运行八-etf-回测并查看结果)。

`run_backtest.py` 通过 wtpy 的 `WtBtEngine` 和 `BaseCtaStrategy` 运行。缺省策略用一只 ETF 的闭合日线验证一次模拟买入和平仓。指定 `--retained` 时改用八 ETF 共振 1.2.2。该脚本的两种模式都只接受回测上下文；`observe.py` 提供单独的实时只读观察策略。

Mac 读取本机冻结行情、运行八 ETF 并在观衡查看结果，见[Mac 本地历史回测教程](macos-local-history.md)。下面的 PowerShell 示例用于 Windows QMT。

## 单 ETF 验收

在仓库根目录运行 PowerShell。下面的 `$python` 指安装 wtpy 的独立 Python 3.10+ x64 环境，`$dll` 指本次实际构建的 WtBtPorter.dll，`$loader` 是本次实例的私有 `replayer.history_loader` JSON 对象。先在该 wtpy 环境的 `wtpy/wrapper/x64` 安装这次构建及其运行依赖，程序按 SHA-256 核对实际要加载的 DLL。输出目录每次使用新路径。

```powershell
$demo = Join-Path (Get-Location) 'strategies\strategy_v1_wtpy'
$python = '<wtpy 环境>\Scripts\python.exe'
$dll = '<构建输出>\WtBtPorter.dll'
$bootstrap = Join-Path (Get-Location) 'src\QmtAdapters\wtpy_windows.py'
$deps = '<本次编译依赖前缀>\Library\bin'
$sdk = Join-Path (Split-Path $dll) 'sdk'
$loader = '<私有配置目录>\history-loader.json'
$config = Join-Path $demo 'example\configbt.json'
$log = Join-Path (Get-Location) 'dist\WtBtRunner\logcfgbt.yaml'
$out = Join-Path $env:TEMP ('qmt-wtpy-' + [guid]::NewGuid())
& $python -I -B $bootstrap --porter $dll --dll-dir $sdk --dll-dir $deps "$demo\run_backtest.py" --built-porter $dll --config $config --log $log --loader $loader --start 202401030930 --end 202401091500 --output $out
if ($LASTEXITCODE -ne 0) { throw 'wtpy 回测未完成' }
Get-Content "$out\result.json"
Import-Csv "$out\observed-bars.csv"
```

示例基础资料用于 2024-01-02 至 2024-01-09 的演示。交易时间为 09:30–11:30 与 13:00–15:00，持仓按现金 ETF、100 份一手及 T+1 模拟，费用按成交额的 0.03% 模拟。换窗口时，提供覆盖目标日期的休市表、适用产品和费率，并把起止时间、QMT 加载器窗口和证券范围一起调整。开始前至少留一个预热交易日，结束前留足买入、卖出和观察实际平仓的交易日。

每次运行创建空的 WT 存储和独立输出目录。程序核对每日最后一根日线的日期、OHLCV 与成交额，并写入 `observed-bars.csv`。有独立从 QMT 取出的同证券、同窗口、未复权日线时，加上 `--source-bars <CSV>`，程序逐日比对列 `date,open,high,low,close,volume,amount`。日期为 YYYYMMDD，成交量为份，金额为元。覆盖不足、回调异常、资金记录为空或模拟买卖不足两笔会返回非零。正常完成后 `result.json` 含 DLL 摘要、计算日数、资金行数和成交行数；`outputs_bt/qmt_history_smoke` 包含 `funds.csv` 和 `trades.csv`。

### 用自带 wtpy 库单独诊断

原生回调诊断读取本目录的合成 CSV。它可在安装新 DLL 前验证 Python 包装、回放时钟、头寸和文件输出。使用本次测试的 wtpy 随附 DLL 路径作为 `--built-porter`。成功收据的 `source` 为 `wtpy_callback`。QMT 历史接入验收使用上一节命令，收据的 `source` 为 `qmt_proxy`。

```powershell
$original = & $python -c "from pathlib import Path; from wtpy.wrapper import WtBtWrapper; import wtpy; print(Path(wtpy.__file__).parent / 'wrapper' / 'x64' / 'WtBtPorter.dll')"
$diagnostic = Join-Path $env:TEMP ('wtpy-callback-' + [guid]::NewGuid())
& $python -B "$demo\run_backtest.py" --built-porter $original --config $config --log $log --callback-diagnostic --source-bars "$demo\synthetic-days.csv" --start 202401030930 --end 202401091500 --output $diagnostic
```

## 八 ETF 共振 1.2.2

`resonance.py` 让标准 wtpy CTA 回调复用现有 `RetainedBacktestSession`。闭合日线、原生持仓、入场时间、四项资金、目标回读和用户状态来自同一 `CtaContext`。已有的纯核、复权模型、辅助字段缺失规则、周期退出和 NSQ 资金份额规划仍由原模块执行。策略在当日收盘逐证券将 WT 原价序列与冻结输入的完整可见前缀比对，差一日或 OHLCV 不符即中止。因子批次采用原 `RetainedHistoricalModel` 声明的最终批次前复权研究假设，数据归档的历史首次可知时间和修订历程依旧未知。

使用已安装 wtpy 且与新 DLL 匹配的独立 Python 3.12+ x64 环境。当前 checkout 的 wtpy 打包配置固定 pandas 1.3.5，该版本没有 Python 3.12 Windows wheel。选用经验证的 3.12 wtpy 运行环境，或在独立研究环境安装与本机 Python 对应的 numpy、pandas、PyYAML、chardet，再用 `pip install --no-deps <wtpy 源码目录>` 安装同一包装，先运行上一节回调诊断。原生回测层以外的 wtpy 模块有各自依赖。

```powershell
$python = '<wtpy 及新 DLL 所在的 Python 3.12+ 环境>\Scripts\python.exe'
& $python -m pip install .\integrations .\strategies\strategy_core .\strategies\strategy_native .\strategies\strategy_v1_wtpy .\apps\wt_runtime
& $python -I -B $bootstrap --porter $dll --dll-dir $sdk --dll-dir $deps "$demo\run_backtest.py" --built-porter $dll --config '<有完整交易日历、八 ETF 及核准费用的 configbt.json>' --log $log --loader $loader --retained '<冻结回放输入.json>' --start <YYYYMMDDHHMM> --end <末日YYYYMMDD1500> --output '<新目录>'
```

输入沿用 `guanheng.retained-replay-input.v1`，包括八只证券原始日线、分析窗口、因子批次、辅助观测、可见时点、理论本金与费用来源。QMT 的 K 线查询只供应其中的原生行情，无法据此生成申赎份额等辅助观测。每次从模拟空仓开始。收到实际持仓后，原策略根据原生入场时刻建立周期。每次成功求值产生的八角色目标、退出和数量阶段写入 `decisions.json`；资金和成交在 `outputs_bt/resonance_v1`。最终结果要求所有预期决策日均收到回调，且至少一次已完成百日预热并成功求值。

已有研究归档时，可复用同目录的 `input.json`、`sessions.json`、`commodities.json`、`contracts.json`、`holidays.json`、`fees.json`。按下列步骤先查看归档，再经当前配对读取八只 ETF 的未复权日线。Agent 的日历范围须覆盖检查结果中的 `first_day` 到 `last_day`。启动器沿用冻结前复权批次、辅助数据、单位及基础资料；所有辅助字段覆盖数为零时，依赖这些字段的信号仍按缺失求值。

```powershell
$archive = '<历史归档绝对路径>'
& $python -B "$demo\run_archive.py" --archive $archive --inspect-only
if ($LASTEXITCODE) { throw '无法读取八 ETF 冻结输入' }
$out = Join-Path $env:TEMP ('resonance-archive-' + [guid]::NewGuid())
$archiveRoot = '<观衡回测归档页配置的根目录>'
& $python -I -B $bootstrap --porter $dll --dll-dir $sdk --dll-dir $deps "$demo\run_archive.py" --archive $archive --history-origin qmt_terminal --loader $loader --built-porter $dll --log $log --output $out --decision-days 2 --archive-root $archiveRoot
if ($LASTEXITCODE) { throw '八 ETF 归档回放未通过' }
Get-Content "$out\result.json" -Raw
```

`--decision-days 2` 在最后两个调度日运行策略，预热仍读取整个归档窗口。全期间回放时，将该参数设为检查结果中的 `schedule_dates` 减一（首日预热），并换用一个新输出目录。每次运行会在新的 WT 存储中向当前 Proxy 只读查询；QMT 缺数或回读值与归档不一致时，由加载器或策略核验报告失败。

`--archive` 读取已冻结的输入。`--archive-root` 指定结果发布目录，与私有运行目录 `--output` 分开。八 ETF 的 `run_backtest.py --retained` 也支持同一发布选项。省略 `--archive-root` 时，原生回测输出保存在 `--output`。发布成功后用终端 `ARCHIVE` 行中的运行 ID 打开观衡回测归档，在 `$out\outputs_bt\resonance_v1` 查看原件。归档内的资金和逐笔成交 CSV 保留原始字节，`wtpy-completed.json` 记录每张表的 SHA-256、行数及实际行情来源；v2 同时发布已有的持仓、信号、平仓和逐日策略决策；只有表头的成交文件代表该次回测零成交。页面资金净值按输入中的初始本金加原生 `dynbalance` 计算。

## 运行在线策略

安装包中的 `Run-Strategy.cmd` 运行八 ETF 的实时求值、限价委托、逐笔对账和重启恢复。WT 提供盘中 Tick，QMT Proxy 自动提供沪深交易日历、已闭合日线与账户数据。在线运行可直接使用包内策略配置模板，无需生成决策输入 JSON。策略从已对账的开仓成交恢复持仓周期和退出记忆；无法核实的持仓会阻止执行。仿真与实盘由 QMT Proxy 的配对账户区分。配置、私有运行目录和启动步骤见[Windows 运行手册](../../docs/runbooks/windows-packaging.md#启动八-etf-在线策略)。

## 在 wtpy 的实时上下文做只读验证

`observe.ResonanceObserver` 可注册到只配置了行情的标准 `WtEngine`。它在沪深 300 ETF 的分钟调度上读取最新输入，按 WT 的八证券未复权日线逐日核对 OHLCV 和成交额，再以 1.2.2 的 `evaluate_current_view` 计算当时可知的目标权重与退出结果。观察器只读取 WT 行情，没有目标仓位 setter、交易客户端或模拟成交。

准备原运行时发布方当时可见的 `guanheng.retained-resonance-input.v1`，包括标记接收时间的历史与复权观测、实际持仓周期及上一轮 `next_exits`。发布方应以原子替换方式更新私有输入文件。观察结果可单独归档。重新启动后的第一份输入仍须有**原周期身份和退出记录**，这样已触发的移动止损才会沿用。WT 的策略虚拟仓位无法证明券商账户内的策略归属。实盘数量规划、账户对账和真实委托恢复由各自的运行模块负责。

在已初始化且仅连接行情的 wtpy CTA 宿主中注册如下。将本目录加入 Python 模块路径，将 `read_input` 接到可信输入发布方；`volume_unit` 对应原输入的成交量单位，可取 `share` 或 `lot`，QMT Proxy 给 WT 的日线量以份为单位。

```python
import json
from pathlib import Path
from observe import ResonanceObserver

source = Path(r"<私有目录>\current-input.json")

def read_input():
    try:
        return json.loads(source.read_bytes())
    except FileNotFoundError:
        return None

def show_result(result):
    print(result["input_sha256"], result["targets"], result["next_exits"])

engine.add_cta_strategy(ResonanceObserver(read_input, show_result, print, volume_unit="share"))
```

行情不一致、输入晚于 WT 时钟、持仓快照过期或同周期的退出记录丢失时，该轮只报告原因。下一份合格输入可继续观察。同一截止在当前进程只确认一次；跨进程保存结果时可按 `input_sha256` 去重。只读验证使用带有效截止的当前输入，研究回测使用上一节的冻结输入。盘后没有新的调度回调时，观察器会等下一次调度。

### 分钟主 K 线的行情写入者

实盘 CTA 依赖分钟主线时，先启动 WT 自带的 QuoteFactory。它用 ParserQmtProxy 接收行情，WtDataStorageLifecycle 写入本地分钟块后才把同一 Tick 转发给 ParserUDP。CTA 的 Reader 读取同一存储目录，在 WT 调度时交付已闭合分钟。每个目录运行一个写入者。

以下 PowerShell 从仓库根目录执行。`$wt` 是含顶层 `basefiles` 的实时 WT JSON，`$build`、`$pair` 和 `$deps` 分别是本次构建目录、已配对的私有目录和构建依赖 DLL 目录。`$storage` 为该行情实例的数据目录，`$run` 为新的私有配置输出目录。替换代码列表以覆盖所有需要实时分钟线的证券；交易时段、合约和节假日采用实际部署的基础资料。

```powershell
$repo = (Get-Location).Path
$quoteFactory = Join-Path $repo 'dist\QuoteFactory'
& $python -B "$repo\src\QmtAdapters\examples\minute_feed.py" --basefiles $wt --client "$pair\client.json" --storage $storage --statemonitor "$quoteFactory\statemonitor.yaml" --output $run --code SSE.510300
if ($LASTEXITCODE) { throw '分钟行情配置生成失败' }
Copy-Item "$build\ParserQmtProxy.dll" "$quoteFactory\parsers\"
Copy-Item "$build\WtDataStorageLifecycle.dll" "$quoteFactory\"
$env:PATH = "$build\sdk;$deps;$env:PATH"
Push-Location $quoteFactory
try { & .\QuoteFactory.exe -c "$run\factory.json" -l .\logcfgdt.yaml } finally { Pop-Location }
```

保留 QuoteFactory 窗口。将 `cta-feed.json` 的 `parsers` 和 `data.store.path` 应用到 CTA 实例，保留原有 `data.history_loader` 等其余设置。把仓库 `dist/WtRunnerCta/parsers/ParserUDP.dll` 放入 CTA 工作目录的 `parsers`。默认转发到本机 UDP 9001，查询端口 3997；如已占用，生成时指定 `--quote-port` 和 `--query-port`。在第二个窗口启动 CTA，收到同一证券跨分钟的行情后，核对 `rt/min1` 下的实时块、分钟结束时间和策略的 `on_calculate` 回调。QuoteFactory 的 `statemonitor.yaml` 需要覆盖合约所属交易时段。
