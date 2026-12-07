# 全新 Windows x64 从克隆到打包观衡与 wtpy

本手册从一台有网络的 Windows x64 电脑开始，生成可拷贝到其他目录或机器运行的 `build\dist\Guanheng-win-x64.zip`。包内包含观衡 Web、wtpy 策略和 QMT 适配器 DLL。构建期间无需安装或登录 QMT，也无需准备账户、配对或历史行情。

## 1. 安装构建工具

打开**管理员 PowerShell（64 位）**，安装 Git、CPython 3.12 x64、带 npm 的 Node.js LTS，以及 Visual Studio 2022 Build Tools。应用构建使用 3.12 x64 的 Windows wheels。C++ 工作负载使用推荐组件安装 MSVC v143 和 Windows SDK。

```powershell
winget install --exact --id Git.Git --source winget
winget install --exact --id Python.Python.3.12 --architecture x64 --source winget
winget install --exact --id OpenJS.NodeJS.LTS --architecture x64 --source winget

$Setup = Join-Path $env:TEMP 'vs_BuildTools2022.exe'
Invoke-WebRequest -UseBasicParsing 'https://aka.ms/vs/17/release/vs_BuildTools.exe' -OutFile $Setup
$Result = Start-Process $Setup -Wait -PassThru -ArgumentList '--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended'
$Result.ExitCode
```

安装器返回 `0` 表示完成，`3010` 表示完成后需重启。若系统没有 `winget`，可通过 Windows 的“应用安装程序”安装它，再执行上面的命令。[WinGet 安装说明](https://learn.microsoft.com/windows/package-manager/winget/) · [Visual Studio 安装参数](https://learn.microsoft.com/visualstudio/install/use-command-line-parameters-to-install-visual-studio?view=vs-2022)

安装完成后，新开一个**普通 64 位 PowerShell**。后续在同一个窗口执行。以下命令将 `$Python` 绑定到实际的解释器路径，检查 pip、npm 和 C++ 工具链。

```powershell
$Python = (py -3.12 -c "import sys; print(sys.executable)")
& $Python -c "import struct,sys; assert sys.version_info[:2] == (3,12) and struct.calcsize('P') == 8; print(sys.executable, sys.version)"
& $Python -m pip --version
git --version
node --version
npm.cmd --version
$VsWhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
& $VsWhere -latest -version '[17.0,)' -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
```

如果提示找不到 `py`，将第一行换成 `$Python = (python -c "import sys; print(sys.executable)")`，或直接将 `$Python` 设为已安装的 3.12 x64 的 `python.exe` 完整路径，再执行后面的检查。最后一行应输出 Visual Studio 安装目录。原生构建脚本会自行加载 x64 编译环境。

## 2. 克隆两个仓库

在普通 PowerShell 中选择用于放源码的父目录。下面以当前用户的 `source` 目录为例。第一个仓库提供构建命令、观衡和策略，第二个仓库提供发行包要收集的 wtpy 源码、基础配置和上游 DLL。

```powershell
$Workspace = Join-Path $HOME 'source'
New-Item -ItemType Directory -Force $Workspace | Out-Null
Set-Location $Workspace
git clone --branch codex/qmt-cpp-adapters https://github.com/fr4ngou/wondertrader.git wondertrader
git clone https://github.com/wondertrader/wtpy.git wtpy
Set-Location .\wondertrader
git branch --show-current
git -C ..\wtpy rev-parse --short HEAD
& $Python -B scripts/project.py build qmt-adapters --help
```

分支应显示 `codex/qmt-cpp-adapters`，帮助中应列出 `--dependency-prefix` 和 `--build-root`。以下命令都从 `wondertrader` 工程根目录执行。

## 3. 编译 C++、构建应用、打包

一行成功后再执行下一行。首次构建需要访问 conda-forge、Python 包源和 npm 包源。

```powershell
& $Python -B scripts/project.py build qmt-adapters
if ($LASTEXITCODE -ne 0) { throw 'QMT 原生组件构建失败' }

& $Python -B scripts/project.py build guanheng-apps --wtpy-root ..\wtpy
if ($LASTEXITCODE -ne 0) { throw '观衡或 wtpy 应用组件构建失败' }

& $Python -B scripts/project.py package guanheng
if ($LASTEXITCODE -ne 0) { throw '发行包组装失败' }
```

| 命令 | 依赖和工作内容 | 默认产物 |
|---|---|---|
| `build qmt-adapters` | 首次自动下载并校验 micromamba，准备 gRPC、Protobuf、Boost、spdlog、RapidJSON、CMake 和 Ninja。后续复用 `build\qmt-deps\`。用 MSVC 编译并收集所需运行库。 | `build\qmt-adapters\native.zip`，七个项目 DLL 和运行依赖 |
| `build guanheng-apps` | 按工程锁文件准备 Python wheels 和 npm 依赖，构建观衡前后端，收集 wtpy、策略代码和运行配置模板。 | `build\guanheng-apps\observer.zip`、`build\guanheng-apps\wtpy.zip` |
| `package guanheng` | 核对三个组件的文件摘要及原生源码版本，加入启动脚本，组装最终 ZIP。 | **`build\dist\Guanheng-win-x64.zip`** |

要确认交付的是完整的运行包，可以检查 ZIP 中的关键入口，记录传输校验用的 SHA-256。

```powershell
$Zip = (Resolve-Path '.\build\dist\Guanheng-win-x64.zip').Path
& $Python -c "import sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); assert z.testzip() is None; assert {'Install.cmd','Observer.cmd','Backtest.cmd','Observe-Live.cmd','config.example.json','RELEASE.json'} <= set(z.namelist()); print('OK',sys.argv[1])" $Zip
if ($LASTEXITCODE -ne 0) { throw '发行包内容检查失败' }
Get-FileHash -Algorithm SHA256 $Zip
```

将最终 ZIP 拷到运行机后，按下文[安装并启动各服务](#安装并启动各服务)操作。运行机使用 CPython 3.12 x64、uv 和 VC++ x64 运行库，源码仓库和 MSVC 只用于构建。

## 4. 后续改动怎样重打包

在同一工作树和构建目录中，按改动重建下列组件，再执行 `& $Python -B scripts/project.py package guanheng`。

| 改了什么 | 组包前执行 |
|---|---|
| C++、Protobuf 或原生编译选项 | `& $Python -B scripts/project.py build qmt-adapters` |
| 观衡客户端、Web 前后端 | `& $Python -B scripts/project.py build guanheng-apps --only observer` |
| wtpy 策略、回测或在线运行入口 | `& $Python -B scripts/project.py build guanheng-apps --only wtpy --wtpy-root ..\wtpy` |
| 仅修改发行包启动脚本或外部配置模板 | 直接执行组包命令 |

如要指定其他构建位置，在三个命令中传入相同的 `--build-root`。切换源码工作树或编译工具链时使用新的构建目录。构建目录包含 CMake 记录的绝对路径。

## 单独打包 QMT Proxy 管理器

需要在 QMT 电脑上部署管理器和 Agent 时，在工程根目录单独执行以下命令。管理器有自己的发行包和安装流程。

```powershell
& $Python -B scripts/project.py build qmt-proxy-manager
```

产物为 `build\qmt-proxy-manager\QmtProxyManager-win-x64.zip`。部署和启动见[Windows QMT Proxy 管理器](build.md#windows-qmt-proxy-管理器)。

## 安装并启动各服务

| 我要做什么 | 从哪里启动 | 何时可以使用 |
|---|---|---|
| 看观衡页面或已有回测归档 | 观衡运行包的 `.\Observer.cmd` | 浏览器可打开观衡首页。浏览已有归档可单独启动 Web。 |
| 用真实 QMT 取行情、历史或账户数据 | QMT 电脑上的 `.\Start-QmtManager.cmd` 和 QMT 终端里的 Agent 模型 | 管理器首页同时显示 Proxy「运行中」和 Agent「已握手」。 |
| 跑一次八 ETF 回测并归档 | 观衡运行包的 `.\Backtest.cmd` | 在设置中填写起止日期，确认授权的历史后端可访问。回测完成后进程退出，结果可在观衡查看。 |
| 验证 wtpy 实盘或仿真账户通道 | 观衡运行包的 `.\Observe-Live.cmd --observe-seconds 30` | 收到 `WT on_channel_ready`，随后观察 30 秒并退出。该观察进程只读。 |
| 运行八 ETF 在线策略 | `.\Run-Strategy.cmd --config <策略配置路径>` | 策略核对输入和账户后经 Trader 插件执行，见[启动八 ETF 在线策略](#启动八-etf-在线策略)。 |

### 首次安装观衡运行包

将 `Guanheng-win-x64.zip` 复制到运行机，解压到一个新的版本目录。在**有 Install.cmd 的目录**打开 PowerShell。运行机准备 CPython 3.12 x64（含 venv、pip）、Microsoft VC++ x64 运行库和 uv。以下示例使用当前用户的 `GuanhengData` 保存外部配置，在其中的独立工具环境安装 uv。

```powershell
$env:GUANHENG_PYTHON = (py -3.12 -c "import sys; print(sys.executable)")
$Data = Join-Path $HOME 'GuanhengData'
$Settings = Join-Path $Data 'settings.json'
$Tools = Join-Path $Data 'tools'
& $env:GUANHENG_PYTHON -m venv $Tools
& "$Tools\Scripts\python.exe" -m pip install uv
.\Install.cmd --config $Settings --uv "$Tools\Scripts\uv.exe"
```

如果没有 `py` 命令，将第一行设为 Python 3.12 x64 的 `python.exe` 完整路径。如果 `uv --version` 已可用，直接执行 `.\Install.cmd --config $Settings` 即可。看到“已安装，运行配置 …”后，日常启动直接使用下列命令。每个命令从解压目录运行；如果系统默认 Python 另有用途，在每个新开的 PowerShell 窗口设置 `GUANHENG_PYTHON`。升级时解压到新版本目录，并在安装时传入同一个外部 `settings.json`。

### 启动观衡 Web

在运行包目录的第一个 PowerShell 窗口运行：

```powershell
.\Observer.cmd
```

保持窗口打开，在本机浏览器访问 `http://127.0.0.1:18143/`。从「策略」进入「回测」查看归档。端口由外部配置的 `web.port` 决定，归档目录由 `archive_root` 决定。新安装的归档页可以为空。回到启动窗口按 **Ctrl+C** 可停止 Web。

### 在观衡查看 QMT 账户

外部运行配置的 \`pair\` 指向当前 QMT Proxy 的配对目录，\`account_monitor_client_config\` 指向获该绑定查询授权的客户端 JSON。两项路径均相对于外部配置文件，也可以填写绝对路径。为按需启用，默认留空。现有配对和客户端凭据可按其授权复用。凭据和快照保存在受控的本地部署目录，观衡 Web 使用回环地址。

运行 \`Observer.cmd\`，在「账户」和「交易记录」核对来源环境及各类记录的时间。资金、持仓、当日委托和成交每 15 秒分别从 QMT Proxy 查询，运行策略和休市不改变采集周期。账户页的「刷新账户」读最新快照。超过 45 秒未发布即提示超时。切换配对后重启 Observer，以新配对重新采集。

### 启动 QMT Proxy 和 Agent

在**安装了券商 QMT 终端的 Windows 电脑**上解压 `QmtProxyManager-win-x64.zip`，使用运行 QMT 的同一 Windows 用户。从含 `Start-QmtManager.cmd` 的目录执行：

```powershell
# 首次部署检查 Python、离线依赖和 SDK
.\Start-QmtManager.cmd --check
# 打开管理器
.\Start-QmtManager.cmd
```

1. **首次配对。** 在向导中填写实际 QMT 安装目录、模型名称和网络设置。若要查账户，在「账户与能力」填写资金账户并选择与终端一致的实盘或仿真环境。做只读验证时关闭「交易写入」。
2. **首次安装模型。** 登录 QMT，在「模型研究」新建与管理器中**同名**的 Python 模型，保存、编译成功并关闭编辑器。回到管理器「设置 → QMT Agent」，点「安装 / 更新 QMT Agent」。
3. **日常启动。** 在管理器「运行状态」点「启动 Proxy」。在 QMT 中重新打开已安装的同名模型，选择终端内置 Python，点「运行」。两端使用同一套配对，首页应显示「运行中」和「已握手」。此时可启动读取真实 QMT 数据的任务。
4. **停止。** 先结束依赖该通道的客户端任务，然后在管理器点「停止 Proxy」，在 QMT 中停止模型。如需保留后台 Proxy，最小化管理器即可。「登录自启」仅启动 Proxy，QMT 的登录和模型运行仍需在终端完成。

管理器使用带 Tk 的 CPython 3.12 x64，多版本环境可设 `QMT_MANAGER_PYTHON`。配对更新、远程客户端证书和网络配置见 [QMT Proxy 部署手册](qmt-proxy-wtpy.md)。

### 运行八 ETF 回测并查看结果

在安装时指定的外部 `settings.json` 中填写起止日期。例如把这两个字段设为：

```json
{
  "backtest_start": "2025-03-03",
  "backtest_end": "2025-03-14"
}
```

日期包含首尾。首次部署在同一文件配置一次 `history_loader`，也可以沿用已有的 `client_config` 或 `pair`。三者按此顺序选用；连接文件和配对路径相对 `settings.json` 解析。使用真实终端历史时，将 `history_origin` 设为 `qmt_terminal`。日线由 WT 加载器只读获取。终端须已有八只 ETF 的日线，覆盖回测区间及预热期。窗口默认向前取一年；使用包内基础资料时，最早从其日历覆盖起点取数。共振策略至少需要 100 根已闭合的共同交易日日线。

在解压并安装好的观衡运行目录执行：

```powershell
.\Backtest.cmd
```

- 包内提供八 ETF 合约、品种、交易时段、模拟费率和覆盖 2024 至 2026 年的休市日历。其他年份可用 `backtest_base_dir` 指定含 `sessions.json`、`commodities.json`、`contracts.json`、`holidays.json`、`fees.json` 的目录。
- 模板的模拟本金 `initial_capital_cny` 为 100 万元，`budget_fraction` 为 0.8，单笔费用预留 `fee_reserve_cny` 为 5 元。策略使用 WT 的模拟持仓、损益和成交，可用份额服从对应品种的交易规则。
- 结果位置由 `runs` 与 `archive_root` 配置，默认分别为 `data/runs` 与 `data/archives`。旧设置只指定 `frozen_archive` 时仍走原冻结回放流程。

终端打印 `PASS` 和本次 `result.json` 路径即表示完成。打开或刷新观衡「策略 → 回测」即可核对资金曲线和逐笔成交。Web 与回测可各自启动，通过同一 `archive_root` 读取和写入报告。

### 让观衡独立读取 QMT 行情

在外部设置文件填写 `pair`（QMT 配对目录）和 `market_client_config`（该配对签发的行情客户端 JSON 路径，例如 `pair/client.json`）。重新启动 `Observer.cmd` 后，行情页可读取当前报价和沪深历史 K 线。K 线范围沿用配对的日历，缺失历史由 QMT 侧准备。若当前 Agent 的日历尚未覆盖当天，行情页仍可展示此前的 K 线，并标注历史有缺口。该入口只调用快照与历史的读操作；策略可独立启停。安装包需要重新构建 `guanheng-apps --only observer` 并重新组装，以安装锁定的 gRPC 与 Protobuf wheels。单独运行观衡时，也可在 Web JSON 里设置 `qmt_market_pair_dir`、`qmt_market_client_config`。

### 启动 wtpy 只读通道观察

在外部 `settings.json` 填写 `pair`（当前只读配对目录）。观察程序会读取其中的 `proxy.json`；默认使用同目录的 `client.json`，若使用单独签发的客户端配置则填写 `client_config`。配对需有账户、持仓、委托、成交查询及交易回报权限。保留 `quote_code`（如 `SSE.510300`）可同时加载行情插件，填空字符串只观察交易通道。

```powershell
.\Observe-Live.cmd --observe-seconds 30
```

终端打印 `WT on_channel_ready` 表示策略收到 WT 交易通道就绪回调。可在终端提示的本次运行目录核对 Trader 日志和 `rtdata.json` 中的资金、持仓。行情推送需有实际行情更新；交易通道就绪本身只证明交易侧已就绪。要持续观察，运行 `.\Observe-Live.cmd`，按 **Ctrl+C** 结束。wtpy 入口会自行加载对应的 WT 引擎 DLL。

### 启动八 ETF 在线策略

仿真和实盘共用同一个入口和同一套策略。QMT Proxy 当前配对的账户决定成交去向。部署两套账户时分别保管客户端证书和策略状态目录；运行配置中只指定对应连接。回测仍用 Backtest.cmd。

1. 将包内的 `strategy.example.json` 复制到版本目录外，填入当前配对签发的 `client_config`、配套 Python SDK 目录 `sdk_dir`（配对中的 sdk 子目录）、`source_id`（Proxy 来源 ID）、`binding_id`（交易绑定）。使用当前 Proxy 账户所授权的客户端。运行机只需要客户端凭据。
2. 此入口面向**从空仓启动且由该策略独占的账户**。填写策略最多投入的人民币金额 `capital_cny`，以及覆盖单笔费用的人民币预留 `fee_reserve_cny`。将 `state_dir` 指向该账户专用且跨版本保留的目录。升级、进程重启都沿用它。账户和策略资金的变更需要核对原持仓与未决委托。
3. 填写 `basefiles`（commodity、contract、session、holiday 四个文件的路径，覆盖八只 ETF）和 `storage`（WT 工作存储）。确认策略预算比例 `budget_fraction`（模板为 0.8）。历史由同一 Proxy 的交易日历及 `QueryBars` 自动提供。首次默认从一年前开始预热；可用 `history_start` 指定首次历史起点（YYYY-MM-DD），至少覆盖 100 个已收盘的共同交易日。Proxy 的日历及终端日线需覆盖该区间。启动器将起点记入策略账本。
4. 核实 QMT 终端的实际登录账户、Proxy 来源和 Agent 握手。首次纳管既有实例时，先从原启动窗口正常退出，并确认原 Python 进程已经结束。沿用原 `strategy.json` 和 `state_dir`。

```powershell
$Strategy = 'D:\GuanhengData\simulation\strategy.json'
.\Run-Strategy.cmd start --config $Strategy
.\Run-Strategy.cmd status --config $Strategy
.\Run-Strategy.cmd stop --config $Strategy
```

省略 `start` 也会进入受管启动。控制记录留在配置旁边的 `strategy.service`。启动状态 `ready` 表示策略进程已进入运行循环，`components.wtpy_execution.channel_state` 表示交易通道是否已连接。观衡 `web.wt_instance_catalog` 可以登记该目录下的 `public/CURRENT.json`，同机同时显示现有 Proxy 与策略状态。

修改策略配置或升级安装包后，先正常停止旧代，再用新运行包执行 `.\Run-Strategy.cmd adopt --config $Strategy` 采用当前配置并启动。受管启动需要新版 WtPorter，构建时先更新原生组件。手动排查可以使用 `foreground`，正常运行只启动同一实例一次。

在观衡配置的 `web.wt_current_file` 填入同一目录下的 `strategy.service/public/CURRENT.json`（`strategy` 对应策略配置文件名），运行状态即可显示 wtpy 进程和交易通道的就绪情况。

收到 `WT on_channel_ready` 后，策略接收八只 ETF 的新鲜 Tick，从 Proxy 读取最近已闭合交易日及以前的原价和等比前复权日线，逐次读取资金、持仓、委托和成交。缺日线、两种口径无法配对或账户过期时暂停本轮。申赎等独立辅助观测保持缺失，沿用原模型对相应信号的处理。信号沿用共振策略求值，执行层使用 wtpy HFT 上下文和 TraderQmtProxy 提交限价单，先减仓再增仓。终端的委托返回表示 WT 已处理调用，交易回调打印 `WT on_trade`。最终以券商委托、成交编号和实际持仓核对。专用目录中的 strategy.sqlite 保留目标、意图、已核实的逐笔和持仓，commands.sqlite 由交易插件保存原命令。再次运行同一命令会沿用两者。跨日未决、命令未知或出现外部持仓时需要用券商记录对账。`stop` 等待策略停止和进程树回收。已发出的限价委托可能仍有效，接续时按原账本对账。
