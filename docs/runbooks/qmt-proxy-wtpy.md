# 用 QMT Proxy 连接 wtpy

[逐文件变更总览](../modules/qmt-cpp-adapters-files.md)

这套接入由终端内的 QMT Agent、同一 Windows 会话内的 Python Proxy 和 wtpy 使用的 C++ 动态库组成。操作已有部署的签名 HTTP 接口时，参见[原配对操作手册](qmt-connection-onboarding.md)。新实例使用自己的模型名、端口和受限目录，可与旧实例同时运行。

开发时可先运行[QMT 离线接口回归](../../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)，用模拟行情和柜台事件核对 SDK、Proxy 和 Agent 的行为。下文使用真实终端核验来源数据、Windows 共享内存与 wtpy 插件。

私有 Agent profile 可指定 `"agent_tick_ms": 20` 做低延迟试验，省略时仍为 100 毫秒。此设置需在新配对生成前填写；以目标 QMT 上的实际调度和 CPU 占用验收后，再决定实盘部署值。迅投公开说明支持 `nMilliSecond` 单位。Windows 模拟基准按 Agent 实际注册的间隔驱动，量化每次缓存外查询的成本。[迅投定时器说明](https://dict.thinktrader.net/innerApi/system_function.html) · [分段基准与复测](../../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)

并发查资金、证券资料或集中读取行情时，可在生成新配对前设置 `"agent_slots": 8`。默认 1 槽，取 2 至 16 时启用多槽共享内存。每个回复载荷仍受 2 MiB 帧预算约束。8 个回复槽及 1 个请求槽合计约占 18 MiB 共享内存。私有 profile 还可用 `"shm_poll_ms": 1` 调节 Proxy 检查回包的间隔，允许 1 至 50 毫秒，默认 5。该值与 QMT 的 `agent_tick_ms` 分别控制两端的等待。部署时将选定的配置写入私有 profile，生成到新目录，再按下节安装同一套 Agent 和 Proxy。已部署的配对继续使用原目录及参数。复测命令和各负载数据见[模拟验收](../../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)。

## 生成并运行历史数据配对

新配对的 `pair.json` 使用 `qmt.proxy-pair.v2`，启动前核对配对文件和 `sdk/` 内生成的 Python 源文件。目录中的存根增删或摘要不符会阻止启动，应使用同一次生成的完整配对。原有 v1 配对仍按原清单校验根文件，v1 未记录存根摘要。

保留实例私有目录中的 `closed-subscriptions.sqlite3`。它按客户端和订阅 ID 保存显式退订记录，供重启后拦截迟到的订阅请求。管理员轮换客户端证书或收回账户绑定后，原流在下一次发送业务数据或心跳时核验权限；客户端用新凭据、原实例身份及游标重连。

从仓库根目录运行 PowerShell。下例假设新机已按[首次安装手册](qmt-connection-onboarding.md)取得终端 SDK 清单和对应的 CPython 许可证。`$Materials` 指向本机实际采集目录，`$ProxyPython` 用已安装的 64 位 Python 3.10+ 创建。示例历史配置的日历覆盖 2024 至 2026 年，部署时按已核实的交易所日历范围填写。示例只读取 QMT 终端已有数据。

```powershell
$Repo = (Get-Location).Path
$Root = Join-Path $Repo '.qmt-runtime'
$Materials = Join-Path $Root 'materials'
$Pair = Join-Path $Root 'proxy-etf01'
$SetupPython = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Path
& $SetupPython -m venv (Join-Path $Root 'proxy-python')
$ProxyPython = Join-Path $Root 'proxy-python/Scripts/python.exe'
& $ProxyPython -m pip install -r "$Repo/src/QmtAdapters/proxy/requirements.txt"
& $ProxyPython -B "$Repo/src/QmtAdapters/qmt_proxy.py" pair --sdk "$Materials/sdk.json" --license "$Materials/CPYTHON-LICENSE.txt" --profile "$Repo/src/QmtAdapters/proxy/readonly.example.json" --out $Pair
& $ProxyPython -B "$Repo/src/QmtAdapters/qmt_proxy.py" serve --pair $Pair
```

首次配对使用尚未创建的本机目录。保留运行 Proxy 的窗口。QMT 中进入「模型研究」，创建具有唯一名称的 Python 策略，保存并编译成功后关闭编辑器。按[QMT 模型安装步骤](qmt-connection-onboarding.md)将新目录下的 `strategy.py` 安装到刚创建的模型，使用这里的 `pair.json` 核对脚本 SHA-256。重开新模型编辑器，点击「运行」，使用终端内置 Python 模拟运行。以后开机复用同一目录运行 `serve` 并启动同一模型。Agent 与 Proxy 完成共享内存握手后才能查询历史。Proxy 开始监听仅说明 gRPC 端口已就绪。

内置 `get_trading_calendar` 使用终端已下载的节假日资料。缺少此入口的券商版本会在 `after_init` 或首次 `handlebar` 用 `get_trading_dates` 读取上证综指、深证成指的日线日期；请在终端内准备目标区间的指数日线。请求中缺少应开市的日期时会报告覆盖不足。扩大 `calendar_coverage` 时同步按交易所公告填写 `calendar_weekday_closures`；日志仅显示入口、市场、日期区间及行数。[迅投内置日历](https://dict.thinktrader.net/dictionary/stock.html) · [指数交易日函数](https://dict.thinktrader.net/innerApi/data_function.html) · [上交所 2024 年休市公告](https://www.sse.com.cn/disclosure/announcement/general/c/c_20231226_5733939.shtml) · [深交所 2024 年休市公告](https://www.szse.cn/disclosure/notice/t20231226_605108.html)

示例中的后两年按两所公布的工作日休市安排填写。验证指定历史区间时，还会核对终端日历或对应市场指数的实际日期。[上交所 2025](https://www.sse.com.cn/disclosure/announcement/general/c/c_20241223_10767108.shtml) · [深交所 2025](https://www.szse.cn/disclosure/notice/t20241223_611283.html) · [上交所 2026](https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml) · [深交所 2026](https://www.szse.cn/disclosure/notice/t20251222_618087.html)

## 只读核验资金、持仓、当日委托和成交

已具备下列权限的配对可直接用于后面的 wtpy 观察。新部署从[行情基础配置](../../src/QmtAdapters/proxy/readonly.example.json)开始，叠加[账户查询与回报流配置片段](../../src/QmtAdapters/proxy/account-reports.readonly.example.json)。片段增加资金、持仓、委托、成交四项查询和 `PollTradeReports`。WT 插件用后者订阅 `WatchTradeReports`。仅配置前四项时，WT 可以进入就绪状态，但回报流会返回 `PERMISSION_DENIED`。

在生成配对的 PowerShell 窗口执行下列命令。沿用上一节的 `$Repo`、`$Root`、`$Materials`、`$ProxyPython`。将 `$Port` 设为本机可用端口，`$Pair` 设为新的私有目录，`$ProfileFile` 设为新的私有配置文件。只把示例中的账号替换到这个私有文件。片段适用于已核实的沪深人民币现货账户，`account_binding` 的币种核实规则见下文。

```powershell
$Pair = Join-Path $Root 'proxy-account-read'
$ProfileFile = Join-Path $Root 'account-read.private.json'
$Port = 18448
if ((Test-Path $Pair) -or (Test-Path $ProfileFile)) { throw '请选择新的配对目录与私有配置文件' }
$ConfigDir = Join-Path $Repo 'src/QmtAdapters/proxy'
$Base = Get-Content -Raw -Encoding UTF8 "$ConfigDir/readonly.example.json" | ConvertFrom-Json
$Extra = Get-Content -Raw -Encoding UTF8 "$ConfigDir/account-reports.readonly.example.json" | ConvertFrom-Json
$AccountId = (Read-Host '当前 QMT 登录的资金账号').Trim()
if (-not $AccountId) { throw '资金账号为空' }
$Extra.trade_binding.account_id = $AccountId
$Extra.account_binding.account_id = $AccountId
$Base.operations = @($Base.operations) + @($Extra.operations)
foreach ($Key in 'writes_enabled','trade_binding','account_binding') {
    $Base | Add-Member -NotePropertyName $Key -NotePropertyValue $Extra.$Key
}
$Base | ConvertTo-Json -Depth 20 | Set-Content -Encoding UTF8 $ProfileFile
& $ProxyPython -B "$Repo/src/QmtAdapters/qmt_proxy.py" pair --sdk "$Materials/sdk.json" --license "$Materials/CPYTHON-LICENSE.txt" --profile $ProfileFile --out $Pair --port $Port
if ($LASTEXITCODE) { throw '生成配对失败' }
& $ProxyPython -B "$Repo/src/QmtAdapters/qmt_proxy.py" serve --pair $Pair
```

保持 Proxy 窗口运行，按上一节的模型安装步骤加载这次生成的 Agent，在 QMT 模型研究中点击「运行」。以后重启复用该配对。另开 PowerShell，设置相同的路径，先核验账户读取。使用现有配对时，`--binding` 填其 `trade_binding.binding_id`，新模板默认 `stock-account`。已有配对继续使用其原值（例如 `account-read-demo`），无需更名或重新配对。

```powershell
$Report = Join-Path $Root ('accounts-' + (Get-Date -Format yyyyMMdd-HHmmss) + '.json')
$Binding = (Get-Content -Raw -Encoding UTF8 "$Pair/proxy.json" | ConvertFrom-Json).channel.profile.trade_binding.binding_id
& $ProxyPython -B "$Repo/src/QmtAdapters/qmt_proxy.py" account-evidence --pair $Pair --binding $Binding --out $Report
if ($LASTEXITCODE) { throw '账户查询验收未通过' }
```

四项独立查询都返回 `status=OK`、`complete=true` 后进程退出码为 0。报告包含状态、页数、记录数、来源交易日和资金币种依据，持仓、委托、成交可返回零条。某项失败时，`complete=false`，页数和记录数仅统计已核验的部分，其他项继续查询。

终端资金对象明确返回 `CNY`、`RMB` 或 `人民币` 时，资金报告记录 `currency_source=qmt`。部分券商返回空字符串或省略 `m_strMoneyType`。此时可从该账户已核实的旧私有配置复制 `operation_profiles["account.trade_detail"].limits.account_binding`，作为新私有 profile 中与 `trade_binding` 同级的 `account_binding`。该对象包含 `account_id`、`account_environment`、`currency`、`financial_profile` 四项。配对要求前两项与交易绑定一致，后两项分别为 `CNY` 和 `cny_cash_shsz_v1`。用该 profile 生成新配对并启动对应模型，报告会记录 `currency_source=account_binding`。缺少该绑定时，空币种继续返回 `FAILED_PRECONDITION`。明确外币、未知编码和错误类型始终阻止发布金额。[迅投资金对象字段](https://dict.thinktrader.net/innerApi/data_structure.html) · [迅投资金回调示例](https://dict.thinktrader.net/innerApi/callback_function.html)

## 编译 C++ 动态库

在 Visual Studio 的 x64 开发者环境中运行，确保 `git.exe` 在 `PATH` 中，供 CMake 在构建目录生成 Writer 生命周期模块。设置 `$Deps` 为提供 Protobuf、gRPC 和 Boost 的 x64 安装前缀，`$Spdlog` 和 `$Rapidjson` 为所在头文件的 include 根。使用与当前 WT 配置兼容的版本，调试与发布库分别编译和部署。新 SDK 在同一进程只加载一次。

```powershell
$Build = Join-Path $Root 'native'
cmake -S "$Repo/src/QmtAdapters" -B $Build -G Ninja "-DCMAKE_PREFIX_PATH=$Deps" "-DQMT_SPDLOG_INCLUDE=$Spdlog" "-DQMT_RAPIDJSON_INCLUDE=$Rapidjson" -DCMAKE_BUILD_TYPE=Release -DQMT_BUILD_PLUGINS=ON
cmake --build $Build --target WtBtPorter WtPorter ReaderQmtHistory ParserQmtProxy TraderQmtProxy QmtProxySdk WtDataStorageLifecycle QmtParserSmoke
```

普通 64 位 PowerShell 可直接运行仓库的构建脚本。当前依赖中的 Abseil 要求 MSVC 19.30 或更新版本。脚本支持 Visual Studio 2022 v143 及后续 x64 工具集，优先使用依赖前缀内的 CMake 与 Ninja。只有 VS 2017/2019 的机器可在管理员 PowerShell 中并行安装新版 Build Tools。安装选项见[微软命令行安装说明](https://learn.microsoft.com/en-us/visualstudio/install/use-command-line-parameters-to-install-visual-studio?view=vs-2022)。

```powershell
$Setup = Join-Path $env:TEMP 'vs_BuildTools2022.exe'
Invoke-WebRequest -UseBasicParsing 'https://aka.ms/vs/17/release/vs_BuildTools.exe' -OutFile $Setup
$Process = Start-Process $Setup -Wait -PassThru -ArgumentList '--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended'
$Process.ExitCode
```

安装器退出码 0 表示成功，3010 表示安装完成后需要重启。在工程根目录运行 `python -B scripts/project.py build qmt-adapters` 即可自动准备依赖并编译七个 DLL，默认输出至 `build/qmt-adapters`。缓存与已有依赖目录的用法见[构建手册](build.md#观衡与-wtpy-的独立-windows-发行包)。

单独构建探针或自行管理依赖时，可在新开的普通 64 位 PowerShell 中设置仓库与运行目录变量，再运行下列命令。`$Mamba` 为本机 micromamba.exe 的完整路径，`$Build` 为本次工具集的构建目录；更换编译器时选用新目录。

```powershell
$Tools = Join-Path $Root 'cpp-tools'
& $Mamba create --yes -p $Tools -c conda-forge libgrpc libprotobuf 'libboost-devel=1.85' 'spdlog=1.9.2' rapidjson ninja 'cmake<4'
& "$Repo/src/QmtAdapters/compile-windows.ps1" -DependencyPrefix $Tools -BuildDirectory $Build
$Porter = Join-Path $Build 'WtBtPorter.dll'
$Bins = @((Join-Path $Build 'sdk'), (Join-Path $Tools 'Library/bin'))
```

交付包含两个 Porter、ParserQmtProxy、TraderQmtProxy、ReaderQmtHistory、WtDataStorageLifecycle、共用的 QmtProxySdk 及其运行依赖。wtpy 标准回测入口加载 WtBtPorter，实盘入口加载 WtPorter。启用 QMT 时分别配置 `replayer.history_loader` 和 `data.history_loader`，实盘启用 QMT 历史时另须安装 ReaderQmtHistory。使用 QuoteFactory 写实时分钟行情时加载 WtDataStorageLifecycle。实时行情插件负责行情流，账户查询和写权限由 Trader 配置及服务器侧绑定共同控制。[加载器规格](../specs/qmt-cpp-adapters.md#实盘和回测历史加载器) · [分钟行情部署](../../strategies/strategy_v1_wtpy/README.md#分钟主-k-线的行情写入者)

## 验收 Parser DLL 的只读快照

保持已配对的 QMT 模型和 Proxy 运行。行情配置须允许 `GetSnapshot`、`SetSymbols`、`PollQuotes`。上一节正常构建会生成验收程序；使用过 `-PortersOnly` 的目录需要重新启用插件并构建。将 `$Bins` 设为 SDK 及第三方 DLL 所在目录，`$Code` 换成该 QMT 终端有快照的证券。

```powershell
$env:Path = (($Bins + @($env:Path)) -join ';')
$Code = '510300.SH'
& "$Build/QmtParserSmoke.exe" "$Build/ParserQmtProxy.dll" "$Pair/client.json" $Code
if ($LASTEXITCODE -ne 0) { throw 'Parser 快照验收未通过。' }
```

程序通过 `createParser` 注册 WT 行情回调，订阅该证券，读取首个 WT tick，随后退订并释放插件。独立的 `GetSnapshot` 在订阅前和首个回调后各读取一次 QMT 快照。任一份与回调在证券、交易日、源时间、开高低收相关价格（开、高、低、最新、昨收）、累计量额和盘口各档都一致，程序才输出含 `"result":"PASS"` 的 JSON。活跃行情可能在三次观测间变化，此时可在价格稳定时复验。验收程序仅加载 Parser，适合收盘后验证最近一次快照；盘中增量推送需要在交易时段独立验证。

wtpy 启动实盘时，`WtPorter` 通过 `initParsers`、`initTraders` 遍历配置中 `active: true` 的条目。Windows 下行情条目设 `module: ParserQmtProxy`，宿主先在工作目录的 `parsers` 子目录查 DLL，再查安装目录的 `parsers` 子目录。交易条目设 `module: TraderQmtProxy`，使用对应的 `traders` 子目录和 `createTrader` 工厂。两者都在条目的 `proxy` 下读取 `client.json` 的连接字段。行情可用 `code: SSE.510300` 限定 WT 初始订阅；交易另需 `binding_id` 和私有 `state_db` 路径，`writes_enabled` 缺省为关闭。此处的独立验收程序使用同一套工厂和回调接口，完整 WtPorter 引擎的只读启动见下文。

### Windows wtpy 启动顺序

在新的 64 位 Python 进程中，使用 `src/QmtAdapters/wtpy_windows.py` 启动自己的入口。它先核对 wtpy 环境的 `wrapper/x64` 内的 Porter 与构建产物一致，注册依赖目录并加载本次 MSVC 运行库和对应 Porter，然后才执行入口中的 `import wtpy`。旧版 pandas 可能随包携带旧的 MSVCP140.dll；如由 pandas 先加载，同一进程内的新 Porter 可能在初始化或释放互斥量时发生访问异常。

```powershell
$Bootstrap = Join-Path $Repo 'src/QmtAdapters/wtpy_windows.py'
$SdkBin = Join-Path $Build 'sdk'
$DepsBin = Join-Path $Tools 'Library/bin'
& $WtPython -I -B $Bootstrap --porter "$Build/WtBtPorter.dll" --dll-dir $SdkBin --dll-dir $DepsBin '<回测入口.py>'
# 实盘观察环境使用已配置为只读的宿主入口
& $WtPython -I -B $Bootstrap --porter "$Build/WtPorter.dll" --dll-dir $SdkBin --dll-dir $DepsBin '<只读实盘入口.py>'
```

`--site` 可指向含隔离副本 `wtpy` 的父目录；省略时使用当前 Python 环境。单 ETF 验收脚本自动创建副本并调用相同启动器。

实盘配置使用 `data.history_loader.source: qmt_proxy` 时，从同一构建目录将 `ReaderQmtHistory.dll` 复制到正在使用的 `WtPorter.dll` 旁边。在已准备好隔离副本 `$Site` 的情况下执行以下命令，并在实盘启动命令中加入 `--site $Site`。使用当前 Python 环境时，目标目录改为该环境实际加载的 `wtpy/wrapper/x64`。回测以 `WtBtPorter.dll` 自带的历史加载器启动。

```powershell
Copy-Item -Force -LiteralPath "$Build/ReaderQmtHistory.dll" -Destination "$Site/wtpy/wrapper/x64/ReaderQmtHistory.dll"
```

此时 `data.store.module` 可留空或指定 `WtDataStorage`，宿主自动选择 `ReaderQmtHistory`。也可直接填 `ReaderQmtHistory`。指定其他 Reader 或 DLL 装载失败会使实盘宿主启动失败。[宿主配置](../../src/WtPorter/WtRtRunner.cpp)

## 启动 wtpy 观察交易通道

保持 QMT 模型和 Proxy 在线。在第二个 PowerShell 窗口中设置 `$Repo`、`$Root`、`$Pair`、`$Build`、`$Tools`。将 `$WtPython` 替换为**已安装 wtpy 的 Windows x64 Python**，`$WtpyRoot` 指向包含 `demos/common` 和 `demos/hft_fut` 的 wtpy 源码目录。以下操作使用当前编译的 `WtPorter.dll` 和 `TraderQmtProxy.dll`。[只读观察策略](../../src/QmtAdapters/examples/wtpy_channel.py)

```powershell
$WtPython = '<wtpy 环境的 python.exe 完整路径>'
$WtpyRoot = '<wtpy 源码目录>'
$Adapters = Join-Path $Repo 'src/QmtAdapters'
$SdkBin = Join-Path $Build 'sdk'
$DepsBin = Join-Path $Tools 'Library/bin'
$env:Path = "$SdkBin;$DepsBin;$env:Path"
$ClientConfig = Join-Path $Pair 'client.json'  # 改过访问地址或轮换证书时，填实际使用的配置文件
$Case = Join-Path $Pair ('observe-' + (Get-Date -Format yyyyMMdd-HHmmss))
$Site = Join-Path $Case 'site'
$Run = Join-Path $Case 'run'
$Pkg = & $WtPython -I -B -c "import importlib.util,pathlib; print(pathlib.Path(importlib.util.find_spec('wtpy').origin).parent)"
if ($LASTEXITCODE) { throw '请检查 WtPython 中的 wtpy 安装' }
if (Test-Path $Case) { throw '请选择新的观察目录' }
New-Item -ItemType Directory -Path $Site -Force | Out-Null
Copy-Item -Recurse -LiteralPath $Pkg -Destination (Join-Path $Site 'wtpy')
Copy-Item -Force "$Build/WtPorter.dll" "$Site/wtpy/wrapper/x64/WtPorter.dll"
& $WtPython -I -B "$Adapters/wtpy_windows.py" --site $Site --porter "$Build/WtPorter.dll" --dll-dir $SdkBin --dll-dir $DepsBin "$Adapters/examples/wtpy_channel.py" --pair $Pair --client-config $ClientConfig --build $Build --wtpy-root $WtpyRoot --output $Run
```

控制台出现 **`WT on_channel_ready`** 表示 Python 策略已收到原生通道就绪回调。观察持续至 Ctrl+C。定时验收可在末尾加 `--observe-seconds 20`。在另一窗口把 `$Run` 指向本次观察目录并检查原生日志：

```powershell
Get-ChildItem "$Run/Logs/Trader" -File | Select-String 'Position data updated|Trading channel ready|PERMISSION_DENIED'
```

`Position data updated` 表示持仓查询已返回；零持仓时策略收到零条逐持仓回调。WT 将资金和持仓写入本次私有运行目录中的 `rtdata.json`，其中 `funds.CNY.balance`、`funds.CNY.available` 和 `positions` 可用于本机核对。该文件含账户数据。

### 观察回报流心跳

保持 wtpy 运行，在第三个 PowerShell 窗口使用带 gRPC 依赖的 `$ProxyPython`，指向相同配对。以下示例独立订阅回报流，收到三次心跳后关闭自己的订阅并以 0 退出。输出仅含心跳序号、Proxy 时间戳和回报帧数。[心跳观察示例](../../src/QmtAdapters/examples/report_heartbeat.py)

```powershell
$Binding = (Get-Content -Raw -Encoding UTF8 "$Pair/proxy.json" | ConvertFrom-Json).channel.profile.trade_binding.binding_id
$ClientConfig = Join-Path $Pair 'client.json'  # 在这个窗口也指定同一份实际连接配置
& $ProxyPython -I -B "$Repo/src/QmtAdapters/examples/report_heartbeat.py" --pair $Pair --binding $Binding --client-config $ClientConfig
if ($LASTEXITCODE) { throw '回报流心跳验收未通过' }
```

Proxy 后台采集的空闲间隔由 `quote_poll_seconds`（行情）和 `trade_report_poll_seconds`（回报）控制。在 150 ms 上限下，读到数据后下一次间隔为 18.75 ms，连续空读后依次回到 37.5、75、150 ms。长时间静默后，第一条外部行情仍要等下一次源轮询。SDK 心跳、终端 Agent 回调周期和共享内存扫描周期各自独立。

默认空闲心跳间隔为 5 秒。连续三行 `heartbeat`、递增的 `proxy_time_ms` 和 `events=0` 表示订阅可用，期间没有收到业务回报。该读数来自独立 SDK 订阅。WT 通道和回报流的授权分别生效：若出现 `PERMISSION_DENIED`，核对实际配对的账户绑定、客户端凭据和 Agent 的 `PollTradeReports` 权限。若返回 `UNAVAILABLE`，核对对应模型是否运行、共享内存是否连接及回报采集是否已追上终端。业务回报投递可在有自然委托或成交事件时另行核验。

## 用单只 ETF 核对实际回放

在另一个 PowerShell 窗口设置相同的 `$Repo`、`$Root`、`$Pair`、`$ProxyPython`；`$WtPython` 指向已安装 wtpy 的 x64 Python，`$Porter` 指向本次生成的 WtBtPorter.dll。`$Bins` 是该构建的 QmtProxySdk.dll 及第三方依赖 DLL 所在目录数组。示例回放沪深 300 ETF（510300.SH），回放前几个交易日的数据用于预热。

```powershell
$Case = Join-Path $Root ('accept-' + (Get-Date -Format yyyyMMdd-HHmmss))
& "$Repo/strategies/strategy_v1_wtpy/accept_qmt_history.ps1" -ProxyPython $ProxyPython -WtPython $WtPython -Pair $Pair -Porter $Porter -DependencyBin $Bins -Output $Case
```

1. `source/source.json` 记录独立 QMT 查询的来源摘要、证券、日期范围和行数；`source/source-bars.csv` 保存逐根对照。
2. 脚本复制 wtpy 到本次私有目录并替换副本中的 Porter。回测从新建的空 WT 存储启动。运行时检查 DLL 摘要，Proxy 日志应记录参考查询和回放器各自的 `SHM QueryBars` 请求。
3. `replay/observed-bars.csv` 是策略实际收到的数据。只有日期、开高低收、成交份数和金额逐根一致，且收到原生结束回调、资金与模拟成交文件有效时，才写 `replay/result.json`。交易及资金文件位于 `replay/outputs_bt/qmt_history_smoke/`。保留整个目录即可复核。
4. 缺少 QMT 历史时，先在终端补齐目标证券、周期和日期，再用全新的输出目录运行。策略自带的 synthetic-days.csv 用于回调诊断。真实验收以实际 SHM 请求和 QMT 日线对照为准。

八 ETF 策略的 wtpy 适配及其冻结输入要求见[策略说明](../../strategies/strategy_v1_wtpy/README.md)。

### 查看资金曲线和逐笔成交

**WT 原生查看器**直接读取 `outputs_bt`。在 Windows 已装 wtpy 及其监控依赖的环境中，从私有工作目录运行以下命令，保留窗口。工作区列表会写入启动目录下的 `data.json`。

```powershell
& $WtPython -c "from wtpy.monitor import WtBtSnooper; WtBtSnooper().run_as_server(host='127.0.0.1', port=8081)"
```

浏览器打开 [WT 回测查看器](http://127.0.0.1:8081/backtest/backtest.html)，添加本次回放的 `outputs_bt` **目录**作为工作区，再选择 `resonance_v1`（八 ETF）或 `qmt_history_smoke`（单 ETF）。资金明细和成交明细分别来自该策略目录的 `funds.csv`、`trades.csv`。这两项可独立于行情 K 线图查看。后续独立回放使用新的输出目录时，在同一查看器中添加相应工作区即可。

在 Mac 使用本机行情文件回放八 ETF，见[Mac 本地历史回测教程](../../strategies/strategy_v1_wtpy/macos-local-history.md)。

**观衡回测归档页**可以在同一列表查看既有 WT 报告和八 ETF 的 wtpy 原生结果。先在观衡 Web 配置中取得 `backtest_archive_root` 的绝对路径。将它传给本次回测的 `--archive-root`，并为 WT 原生输出单独指定一个全新的 `--output` 目录。以下命令沿用[八 ETF 策略说明](../../strategies/strategy_v1_wtpy/README.md)中的 wtpy 解释器、启动器、DLL 和历史加载器变量。

```powershell
$archiveRoot = '<Web 配置 backtest_archive_root 对应的目录>'
$frozen = '<含 input.json 和 WT 基础文件的八 ETF 冻结输入目录>'
$info = & $python -B "$demo\run_archive.py" --archive $frozen --inspect-only
$days = ($info | ConvertFrom-Json).schedule_dates - 1
$out = Join-Path $env:TEMP ('wtpy-replay-' + [guid]::NewGuid())
& $python -I -B $bootstrap --porter $dll --dll-dir $sdk --dll-dir $deps "$demo\run_archive.py" --archive $frozen --history-origin qmt_terminal --loader $loader --built-porter $dll --log $log --output $out --decision-days $days --archive-root $archiveRoot
if ($LASTEXITCODE) { throw '八 ETF 回放或发布失败，请查看本次输出' }
```

使用 `run_backtest.py --retained …` 时也可追加相同的 `--archive-root`。回测结束且校验通过后，控制台的 `ARCHIVE` 行给出本次运行目录。里面的 `wtpy-completed.json` 记录策略版本、回测窗口、起始本金、原生资金与成交文件的 SHA-256 和行数。原文件仍在 `$out\outputs_bt\resonance_v1\`，可继续用 WtBtSnooper 查看。

在[本机观衡回测页](http://127.0.0.1:18143/backtests)选择八 ETF 策略，刷新列表，打开本次运行的“查看分析”。资金明细按 `funds.csv` 的交易日显示，日末权益等于回测起始本金加 `dynbalance`，其中已扣除手续费。逐笔成交按 `trades.csv` 的行序显示。v2 还展示实际提供的持仓、信号、平仓、策略决策和行情来源。通过真实终端配对读取时显式指定 `--history-origin qmt_terminal`；本地回放入口自动登记本地文件。v1 旧报告只记录读取接口。[观衡 Web 设置](runtime-operations.md#研究回测与查看)

### 真实终端验收记录（2026-12-05）

| 验收项 | Windows x64 上的结果 |
|---|---|
| 单 ETF 历史来源 | 空 WT 存储启动。独立对照程序与 WtBtPorter 分别通过共享内存读取 510300.SH 的 14 根日线，两次来源摘要相同。2024-11-11 至 2024-11-22 实际回放的 10 根日线逐根核对通过，生成 10 行资金记录和 2 笔模拟成交。 |
| 八 ETF 历史回测 | 使用策略 1.2.2 的冻结研究输入，每只 ETF 从 QMT 重新读取 250 根日线。2025-11-26 至 2026-12-04 共调度 249 天，其中 151 天进入策略评估，收到 1,992 次 K 线回调，生成 249 行资金记录和 64 笔模拟成交。 |
| 行情 | 验证了证券资料、快照、订阅首帧和退订。原生 Parser DLL 的 WT 回调与独立读取的 QMT 快照一致。盘中新 tick 仍需在交易时段复验。 |
| 账户 | 首次读取时资金对象的币种为空，旧配对的 `GetAccount` 返回 `FAILED_PRECONDITION`。复用原接入同账户的人民币现货绑定后，真实终端资金、持仓、委托和成交四项只读查询均完整返回。资金币种依据为 `account_binding`，总资产、可用资金、冻结资金和证券市值均存在。此次核验未启用交易写入。 |
| wtpy 通道与回报流 | 使用只读配对，策略收到 `on_channel_ready`，WT 资金和空持仓与独立查询一致。Trader 调用 `WatchTradeReports` 后，同一流收到四个约隔 5 秒的数据帧；独立 SDK 解码出三次心跳。两端交易命令均为零。 |

### 修复后的隔离回归

Windows x64 使用独立检出目录和现有依赖前缀，运行 `compile-windows.ps1 -RegressionProbes` 构建 Parser、Trader、两个 Porter、历史 Reader、Writer 和探针。Windows 与 macOS 各通过 79 项 QMT mock。Windows 的 Parser 与 Trader DLL 通过行情游标重建、回报追平、重启挂单归属和跨日仓位核验。原生 Reader 和回测器验证了历史截止点、真实 Tick、空集及查询失败。同步和异步 Writer 两种运行方式均使原生 CTA 在 09:31 和 09:32 收到分钟回调。本轮使用模拟 Agent 和隔离目录，保留真实终端和配对。

## 在观衡系统状态中查看

在已有 Proxy `serve` 命令和 wtpy 只读观察启动命令末尾分别增加一个参数。为两个服务分配不同的专用状态目录，与配对、回测和策略运行输出目录分开。目录由运行进程写入，观衡以只读权限访问。服务重启沿用同一目录。

```powershell
# 在各自现有命令末尾追加，下面两行是参数示意。
# qmt_proxy.py serve ...       --public-status-dir "$PublicRoot/proxy"
# wtpy_channel.py ...          --public-status-dir "$PublicRoot/channel"

# 独立新部署生成清单；已有观衡清单时，将这两项追加到原 instances 数组。
$catalog = [ordered]@{schema='guanheng.wt-instance-catalog.v1'; instances=@(
    @{label='qmt_proxy'; wt_current_file=(Join-Path $PublicRoot 'proxy/CURRENT.json')},
    @{label='wtpy_channel'; wt_current_file=(Join-Path $PublicRoot 'channel/CURRENT.json')}
)}
[IO.File]::WriteAllText($CatalogPath, ($catalog | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
```

`$PublicRoot`、`$CatalogPath` 使用部署机上的绝对路径；路径含中文时使用不带 BOM 的 UTF-8 写 JSON。将同机观衡 Web 配置的 `wt_instance_catalog` 指向清单，重启 Web 并进入「系统状态」。服务组中可以分别查看 Proxy、共享内存、配有回报能力时的回报源，以及 wtpy 只读通道。浏览器页面从现有的只读 HTTP 接口刷新。观衡无需配对文件、账户、证书或交易密钥。[字段及新鲜度](../modules/observer-platform.md#qmt-proxy-与-wtpy-只读通道)

打开 `/operations`，在「WT 服务组健康」中展开对应服务。Proxy 就绪表示本地服务已监听；查看「QMT Agent 共享内存」可确认握手，查看「交易回报源追平」可确认当前连接已追平。「wtpy 只读交易通道」由 WT 的通道回调更新。示例观察时长结束后会发布已停止，收到通道断开回调后会退出并发布失败。

本地浏览器验收使用两个脱敏状态发布者。首次加载显示「2 个服务，0 个不可用」，模拟 Agent 链路断开并点击「重新读取状态」后显示「2 个服务，1 个不可用」，独立发布的 wtpy 通道仍显示就绪。部署机可用同一页面核对实际启动的服务。

## Windows 桌面管理器

在工程根目录用 Python 3.10+ 构建 Windows 发行包。默认输出目录为 `build/qmt-proxy-manager`，可用 `--output "<其他目录>"` 指定位置。

```powershell
python -B scripts/project.py build qmt-proxy-manager
```

在 QMT 主机解压 `QmtProxyManager-win-x64.zip` 到固定的程序目录。登录运行 QMT 的 Windows 用户，在含 Tcl/Tk 的 CPython 3.12 x64 环境中运行 `Start-QmtManager.cmd`。包内附带离线依赖。现场账户、客户端私钥和实例配对目录由部署者单独保存。

每份解压目录使用一个默认实例，本机登记在启动脚本旁的 `manager-data/instances.sqlite3`。原地升级保留该目录及原配对，唯一有效的旧登记自动沿用；多套旧登记只选择一次。若只有程序目录下的 `pair`，向导核验后让你补充模型位置；外部配对可通过「沿用已有配对」选择原目录。保留既有配对的绝对路径以复用其客户端凭据。

1. 首次打开管理器，先选「创建新配对」或「沿用已有配对」，再在向导的「安装与模型」「账户与能力」「网络设置」核对部署参数，按所选方式点「保存并生成新配对」或「沿用配对并继续」，随后直接进入日常设置的「QMT Agent」页。完成模型安装并运行后，在首页查看握手。已有默认配对的管理器启动后直接进入运行状态。点右上角「设置」可进入配置页。「常规」提供配置导入、导出和登录自启，点左侧「← 运行状态」回到首页。换机可先从已配置的管理器「设置 → 常规 → 导出配置」，在新机「导入配置」预览差异，核对本机路径、补填账户。原有的私有 Agent 能力 JSON 也可以通过同一导入入口载入。导出的是部署参数；证书、密钥、资金账号和当前交易写入状态保留在原机器。
2. 先在 QMT「模型研究」创建与管理器配置同名的专用 Python 模型，保存并点击「编译」。确认编译成功后关闭编辑器。更新已有且已编译的模型时，先停止模型并关闭编辑器。在管理器「设置 → QMT Agent」页确认目标为 `<QMT安装根>/python/<模型名>.py`，点击「安装 / 更新 QMT Agent」。替换已有模型文件时，管理器经确认后先将原文件备份到配对目录的 `model-backup-*.bak`，并核验写入摘要。文件内容一致时可直接复用。备份可能含上一代私钥材料，保留在本机。恢复时先停止模型、关闭编辑器，从相应的原配对重新安装。
3. 在管理器启动 Proxy，再在 QMT「模型研究」打开模型，使用终端内置 Python 点「运行」。管理器「运行状态」会分别显示进程、Agent 握手与业务成功时间。休市没有新 Tick 时，通过只读历史查询核验数据链路。点窗口右上角 ×，当前实例已停止时直接退出。运行中点「确定」会等待当前 Proxy 停止后退出，点「取消」返回管理器。需要保留服务时可最小化窗口。
4. 在远端 WT 机执行 SDK 的 `client-init`。把 CSR 交给管理员，在「设置 → 客户端与权限」签发公有证书。WT 机带上证书及该配对的 `ca.pem` 执行 `client-activate`。账户访问只授对应绑定。所有已获该账户授权的客户端共用实例交易模式。列表显示证书到期时间、流数量或最近活动。撤销或轮换前核对选中的指纹和受影响实例。[SDK 客户端操作](../../src/QmtAdapters/sdk/README.md)
5. 登录自启只管理选中的 Proxy。QMT 登录、模型运行仍在终端内完成。运行状态页显示配对绑定的账户环境，纯行情实例显示「未绑定账户」。在首页启停 Proxy，在「设置 → 常规」切换登录自启；停止前提示受影响的活动流数。当前登录环境由 QMT 终端管理。打开「设置 → 网络设置」页签可编辑监听地址、端口和客户端访问地址。保存后会在页内显示结果。新地址或端口在下次启动时生效；如需马上应用，点「立即重启以应用」并确认断开当前连接。管理器沿用同一个 CA、配对和交易日志；新 DNS 名称超出原服务端证书覆盖范围时会换发服务端证书。访问目标变更时，在各 WT 上更新 SDK 客户端配置的 `endpoint`。上面的 wtpy 通道与回报心跳命令都支持 `--client-config`，省略时读取配对里的 `client.json`。如使用配对中自带的 `client.json`，先复制到单独的私有运行目录再调整端点，保留证书路径和客户端 ID 路径。

在「设置 → 账户与能力」使用「交易写入」开关切换整个实例的下单和撤单权限，保存后对新受理命令立即生效，并在重启后保留。新实例默认只读。「账户与能力」中输入有效资金账号后即可预选「交易写入（新配对）」。更换账号或实盘／仿真环境会清除预选。选择读写时，保存会显示目标环境与账号尾号；新配对核验、登记后才应用，原配对保留原模式。保存后转到「QMT Agent」安装更新。同一份支持交易的 Agent 可反复切换，两种模式使用原有证书和模型。只订阅行情、没有账户绑定的客户端仍无法交易。历史下载权限独立设置。

在「QMT Agent → 模型与部署路径」修改安装目录、模型名或下次采集用的解释器及许可证。在「账户与能力」填写资金账号、选择与 QMT 登录一致的环境；新配对按绑定账户范围交易。旧配对可继续沿用；若旧配对曾配置逐证券限制，保存账户配置时请核对取消限制的提示，点「解除旧证券限制并生成新配对」才执行。旧配置文件含有限制时请沿用原配对，或在向导中按账户重新配置。已绑定账户的旧查询 Agent 可在「账户与能力」页直接保存升级。账户或能力变更需要重新配对时，页面会提示安装 Agent 和更换客户端凭据，点「保存并生成新配对」执行。旧 Proxy 须先停止并关闭其登录自启，新配对核验通过后才设为默认。按提示安装并在 QMT 中运行新 Agent，客户端换用新配对凭据。仅切换已具备交易能力实例的只读/读写状态时，在「设置 → 账户与能力」操作即可。升级前先停止旧 Proxy，再用新版启动。新版首次使用旧配对时默认只读；旧证书保留账户范围，旧的逐客户端写入位不再参与鉴权。启用读写前核对所有已绑定账户的客户端。

管理器默认将公开状态发布到配对的同级目录 `<配对目录名>-status/CURRENT.json`。要在观衡查看这台 Proxy，将前文观衡清单的 `wt_current_file` 指向该文件，确保 Web 进程可读取整个公开目录。Web 与 QMT 分机时，可以向 Web 机只读共享这个状态目录，保留 `CURRENT.json` 和各启动代子目录的相对结构。账户、证书登记、审计和启停操作留在 QMT 主机。关闭管理器或断开远程桌面后，可再次打开并查看当前实例；Windows 注销会结束该用户的交互进程。新向导生成的配对可由同一用户下次登录后复用，旧式固定会话配对继续依照生成时的会话约束运行。

在测试机可从开发工作树复验安装、监听、已安装 Agent 的共享内存握手及重启恢复。使用安装了 Proxy 依赖和 Tk 的 Python，指定配套 SDK 解释器。测试在临时模型目录启动冻结 Agent，用合成证券资料响应只读 RPC。

```powershell
$QmtRoot = Read-Host 'QMT 安装根目录'
$env:QMT_MANAGER_TEST_SDK = Join-Path $QmtRoot 'bin.x64\pythonw.exe'
python -B -m unittest discover -s tests/integration/qmt_cpp_adapters -p test_manager_windows.py -v
```

2026-12-05 Windows x64 隔离验收使用管理器 CPython 3.12.10 和现场 QMT SDK 3.6.8。离线安装、真实 SDK 采集、配对生成和模型文件逐字节核验通过。7 项运行时检查覆盖进程代、模拟异常、真实 gRPC 停止、Windows 快捷方式和跨会话互斥对象。另 1 项端到端检查在两次 Proxy 启动中均观察到已安装的冻结 Agent 通过 SHM 握手，并用同一 SDK 客户端成功读取合成证券资料。重启时原 HTTP/2 连接有一次暂时不可用，调用方重试了只读查询。Windows 桌面确认三个管理页签及模型核验结果。本次使用隔离模型目录和模拟 QMT 回调；生产终端内手工运行及整机重启后登录恢复留待现场验证。

同日使用 Windows 上从管理器提交 `961438df` 构建的发行包，在国金 QMT 终端内完成只读验收。复用已有、端口空闲的行情配对，在 QMT 新建专用 Python 模型并关闭编辑器，再由管理器安装。安装时逐字节核验通过，原有模型保留。在 QMT 模型研究页用内置解释器运行后，管理器先记录真实共享内存握手，再记录 `QueryBars` 和 `QueryAdjustmentFactors` 成功。用新的输出目录查询 `510300.SH`，2024-11-05 至 2024-11-22 取得 14 根日线；wtpy 原生回放在 2024-11-11 至 2024-11-22 的 10 个交易日逐根核对开高低收、成交量和成交额，全部一致。

在该终端点「运行」后，QMT 会重新写入模型文件。现场观察到模型大小和字节摘要变化，配对目录中的源脚本仍通过原清单校验。管理器的「核验已安装文件」只比较磁盘字节；运行后出现差异时，可结合本次启动的握手和实际只读调用确认运行链路。更新模型时先停止该专用模型并关闭编辑器，再核对目标位置、备份及安装。整机重启后的登录恢复仍待现场验证。
