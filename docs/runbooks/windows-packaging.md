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

将最终 ZIP 拷到运行机后，按[解压到工程以外运行](build.md#解压到工程以外运行)安装。运行机使用 CPython 3.12 x64、uv 和 VC++ x64 运行库，源码仓库和 MSVC 只用于构建。

## 4. 后续改动怎样重打包

在同一工作树和构建目录中，按改动重建下列组件，再执行 `& $Python -B scripts/project.py package guanheng`。

| 改了什么 | 组包前执行 |
|---|---|
| C++、Protobuf 或原生编译选项 | `& $Python -B scripts/project.py build qmt-adapters` |
| 观衡客户端、Web 前后端 | `& $Python -B scripts/project.py build guanheng-apps --only observer` |
| wtpy 策略、回测或只读实盘入口 | `& $Python -B scripts/project.py build guanheng-apps --only wtpy --wtpy-root ..\wtpy` |
| 仅修改发行包启动脚本或外部配置模板 | 直接执行组包命令 |

如要指定其他构建位置，在三个命令中传入相同的 `--build-root`。切换源码工作树或编译工具链时使用新的构建目录。构建目录包含 CMake 记录的绝对路径。

## 单独打包 QMT Proxy 管理器

需要在 QMT 电脑上部署管理器和 Agent 时，在工程根目录单独执行以下命令。管理器有自己的发行包和安装流程。

```powershell
& $Python -B scripts/project.py build qmt-proxy-manager
```

产物为 `build\qmt-proxy-manager\QmtProxyManager-win-x64.zip`。部署和启动见[Windows QMT Proxy 管理器](build.md#windows-qmt-proxy-管理器)。
