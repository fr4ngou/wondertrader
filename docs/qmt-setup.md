# QMT 接入、观衡部署与验证

组件关系见[系统设计](system-design.md)，源码入口见[二次开发模块与文件](extension-modules.md)。

## Windows 快速部署

准备 Git、CPython 3.12 x64（含 pip 和 venv）。编译原生插件还要装 Visual Studio 2022 或更新的 Build Tools，勾选「使用 C++ 的桌面开发」。首次部署时在工程根目录运行以下命令。

```powershell
.\scripts\init.cmd
```

`init.cmd` 顺序运行安装和构建，任一阶段失败都会停止。初始化只准备工程运行环境。配对和 Agent 安装在管理器里手动完成。

1. 运行 `.\scripts\start-qmt-proxy.cmd`。在管理器中新建一个业务主通道，将初始交易路由选为「Proxy 本地仿真撮合」。参考端口为 `18443`。确认 QMT 的实际安装目录并填写本机资金账号。仿真资金可在「交易路由与账本」中查看。
2. 需要全推采集时，在同一个管理器再建一个全推数据采集网关，使用另一个模型名和端口，例如 `18444`。全推实例只读，无需填写资金账号。[全推采集与盘后归档](qmt-market-collection.md)
3. 在 QMT 中分别创建并编译对应的 Python 模型，保存后关闭编辑器。在管理器中选中各自的实例，安装 Agent 并启动 Proxy，再回 QMT 运行对应模型。确认每个实例都已握手。[Agent 安装与握手](#在-qmt-电脑上部署并确认握手)
4. 运行 `.\scripts\start-guanheng.cmd`，打开 <http://127.0.0.1:18120/>。同机只有一个业务实例时，观衡自动接入它的行情和只读账户查询。

初始化从证券目录生成全推用的 `build/contracts.json`，已有合约表会保留。新建全推实例时可直接核对向导中的合约表和 WtDtHelper 路径。若证券目录下载失败，可等网络恢复后重新运行 `scripts\setup.cmd`。

需要分步安装、更新或验证时可使用下面的命令。

- `setup.cmd` 自动找 Python 3.12，安装工程专用 uv、wtpy、观衡与前端依赖，生成协议桩和首次运行配置。本机 Node.js 不满足前端依赖时，自动从官网获取 Node.js 22.22.2 Windows x64 并核对 SHA-256。工具放在 `build/deploy-tools`，不用切换系统默认 Python，也不用提前安装 py 或 uv。wtpy 和观衡安装时优先使用显式设置的 uv 源，其次沿用 pip 的公开 HTTPS 源（如阿里云）。观衡仍核对锁文件中的版本和哈希。QMT Proxy 首次构建优先用本机 pip 的公开 HTTPS 源，下载失败后重试 PyPI。所有 wheel 仍按锁文件校验，后续构建优先复用已验证的本地文件。
- `build.cmd` 生成 QMT Proxy 运行目录并自检、发布观衡前端、编译行情与交易插件、SDK、QuoteFactory 和 Writer。单独更新可用 `build.cmd qmt-proxy`、`build.cmd guanheng`、`build.cmd adapters`。更新前先关闭相应程序。拉取代码后如果依赖或协议有变动，先重跑 setup。
- `build.cmd check` 可选。检查管理器、观衡配置、两个样本回测和原生插件 mock。无需登录 QMT，不连接柜台，不启动在线策略。样本结果用临时目录。

日常使用只需启动所需的程序。观衡和 WT 监控各占一个终端，按 Ctrl+C 退出。

```powershell
.\scripts\start-qmt-proxy.cmd
.\scripts\start-guanheng.cmd
.\scripts\start-wt-monitor.cmd
```

第一个命令打开管理器，实例是否自启取决于已有设置。加 `--check` 只检查发行包。观衡默认访问 <http://127.0.0.1:18120/>。原版 WtMonSvr 默认监听 `127.0.0.1:8080`，数据保存在 `build/wt-monitor`。两个 Web 服务均可加 `--port`。查看本地回测无需启动监控。同机只有一个业务实例时，观衡自动连接它，跳过全推实例。WT 监控连接仍需单独配置。初始化和启动观衡均不会给客户端增加交易授权，也不会启动在线策略。

启动时，脚本读取管理器的实例登记和公开行情能力。观衡后端使用业务配对内置的同一只读客户端和 gRPC 连接，按需查询行情以及资金、持仓、委托、成交。账户整轮成功后在内存中缓存 3 秒。切换本地仿真与柜台时，旧路由缓存失效，切换期间页面显示账户数据暂不可用，待新路由就绪后重新读取。观衡启动无需另开采集进程或配置账户快照文件。

自动配置仅在本次运行生效，不改写 `guanheng.local.json`。已手工配置同一业务实例的内置客户端时，仍可自动补齐账户直查。已指定其他行情源或账户来源时沿用原设置。没有业务实例或有多个业务实例时，脚本会提示。创建或更换配对后请重启观衡。

观衡的 `build/guanheng/.venv` 与策略、监控共用的 `build/wtpy` 都由同一个 3.12 创建，依赖各自隔离。wtpy 0.9.9.3 声明的 pandas 1.3.5 没有 3.12 对应的 wheel，安装脚本用 uv 的依赖覆盖功能选用 pandas 2.2.3 和 NumPy 1.26.4，沿用官方 wtpy 的 DLL。直接 pip 安装或 pip check 仍会按上游声明处理。QMT 内置 Agent 沿用券商终端自带的 Python。

如已存在旧版 Python 的 `build/wtpy`，先停止相关进程并将此子目录改名保留。已有 `guanheng.local.json` 会原样保留，检查其中的 `backtest_python` 和 `online_python` 是否指向本工程 `build/wtpy/Scripts/python.exe`。非标准安装位置可将 `QMT_MANAGER_PYTHON` 设为 3.12 的 python.exe 绝对路径。

## 打包 QMT Proxy 和管理器

Proxy 和 Windows 管理器使用 Python，可直接生成 Windows 运行目录，也可生成 ZIP。准备 Git、Python 3.12 和 pip，在包含扩展源码的工程根目录运行下面的命令。打包脚本通过 Git 索引收集共享内存模块、协议和 Agent 源码，因此这些发行文件必须已纳入版本管理。仅在工作目录里看得到、仍显示为未跟踪的文件不会被收齐。

```powershell
py -3.12 -B scripts/qmt_build.py qmt-proxy
py -3.12 -B scripts/qmt_build.py qmt-proxy --no-zip
```

已安装 Python 3.12 但没有 Windows 的 `py` 启动器时，可用该解释器的完整路径代替 `py -3.12`。先运行 `python --version` 确认当前终端使用的版本。

```powershell
$python312 = 'C:\path\to\python312\python.exe'
& $python312 --version
& $python312 -B scripts/qmt_build.py qmt-proxy --no-zip
$env:QMT_MANAGER_PYTHON = $python312
```

原命令名 `manager` 仍可作为别名使用。默认产物为 `build/qmt-proxy-manager/QmtProxyManager-win-x64.zip`。第一次打包会下载锁定版本的 Windows x64 wheel。已有完整 wheel 目录时可传 `--wheelhouse <目录>` 离线打包，另存到指定目录可传 `--output <目录>`。包中带管理器、Proxy、Agent 生成所需的源码和公开模板。私钥、账户配置和已配对的模型由部署机器保存。

使用 `--no-zip` 时，直接生成 `build/qmt-proxy-manager/QmtProxyManager-win-x64`，其中的 `Start-QmtManager.cmd` 可直接运行。重复执行会按发行清单更新程序、公共模板和依赖。配对、管理器设置、本机 Python 环境及采集数据留在原位。更新完成后重新打开管理器。要另建一套运行目录，可用 `--output` 指定 `build` 下的其他子目录。

## 在 QMT 电脑上部署并确认握手

1. 在安装 QMT 的 Windows x64 电脑上进入生成的运行目录，或把 ZIP 解压到独立目录。管理器需要 CPython 3.12 x64（安装时包含 venv 和 pip，界面采用本机环回 HTTP 服务 + Edge `--app` / 浏览器与 Win32 系统托盘，无需安装 Tcl/Tk）。QMT 配套的 3.6.8 解释器用于采集终端 SDK 信息。
2. 在运行目录执行 `.\Start-QmtManager.cmd --check`。它用包内 wheel 准备本地环境并检查启动依赖，无需启动或登录 QMT。检查通过后，运行 `.\Start-QmtManager.cmd` 打开多实例管理器。配置了 Windows 登录自启时，登录任务会直接启动管理器并驻留托盘。
3. 首次启动会自动认领既有单实例 `default_instance` 与 `collection/collection.json`，也可以通过「+ 新建实例」两步向导创建多套独立实例（每套实例独立绑定 QMT 安装目录、模型名与监听端口；如国金实盘、国金仿真、全推采集网关）。业务主通道配对在创建时固化完整行情、历史与账户/下单能力，之后可在「交易路由与账本」中随时切换 **Proxy 本地仿真撮合**（`trade_paper.sqlite3`）或 **直连 QMT 柜台**（`trade_qmt.sqlite3`），无需改动 QMT Agent；全推采集网关则在「数据采集与归档」中配置统一历史行情根目录（`storage_root`）与盘后 DSB 归档时间（默认 `16:00`）。
4. 创建配对前核对本机 QMT 安装目录，`C:\gjzqqmt` 只是默认路径。业务实例要填本机 QMT 资金账号，`000000` 仅为占位提示。全推实例不填账号。生成配对时，`strategy.py` 保存在配对目录，安装时才写入 QMT 模型目录。登录对应 QMT 后，在「模型研究」中新建与实例同名的 Python 模型，保存、编译并关闭编辑器。更新现有模型前先停止该模型并关闭编辑器。回到管理器对应实例的「QMT Agent 与配对」，点击「安装 / 更新 QMT Agent」，并在四步核验条中确认目录、模型和脚本一致。握手在下一步核对。
5. 在管理器顶部启动 Proxy（支持开启「随管理器启动」与「崩溃自动拉起守护」），在 QMT 中打开刚安装的同名模型，用终端内置 Python 运行。回到「运行与拓扑」，分别确认 **Proxy 运行中**和 **QMT Agent 已握手连通**。如果一直等待握手，先核对 QMT 实际运行的模型名，以及安装的 Agent 和当前 Proxy 是否来自同一配对。

异机 WT 客户端还需配置可访问的监听地址并登记客户端证书，见[SDK 使用说明](../src/QmtAdapters/sdk/README.md)。多版本 Python 的选择和升级时如何保留配对，见[随包部署说明](../src/QmtAdapters/distribution/README.txt)。

> **客户端权限与本机管理凭据安全边界**
>
> - **证书默认只读**：所有业务主通道内置本机客户端（`client.pem`）固定为只读，且通过管理器一键签发的新客户端证书默认以只读（`writes_enabled=False`）签发，供观衡行情与只读账户采集器安全复用。需要提交委托/撤单的 WT 在线策略，请在管理器对应实例的「对外接入与证书」中单独签发或显式切换为 **可交易** 证书；全推采集实例始终禁止签发可写证书。
> - **管理器运行时凭据隔离**：已驻留管理器通过单次启动票据（有效期 60 秒）唤醒，本机环回端口与管理 Token（`.manager-server-<hash>.json`）存放在当前登录用户的私有目录（Windows 为 `%LOCALAPPDATA%\Guanheng\QmtProxyManager`，POSIX 为 `0600` 权限目录），依赖操作系统用户目录 ACL 与本机其他账户隔离。
> - **全推采集归档时间窗**：盘后 DSB 归档触发时间仅允许配置在 `15:30–23:59`（避免盘中误触发归档影响 `Writer` 写盘）。

## 构建 WT 侧的 C++ 插件

策略需要用 WT 的 Parser 或 Trader 访问 QMT 时，再构建适配器。Windows x64 构建机需要 Python 3.12 x64 和 Visual Studio 2022 或更新的 C++ Build Tools（桌面 C++ 工作负载）。

```powershell
py -3.12 -B scripts/qmt_build.py adapters
```

原生构建默认在 `build/qmt-adapters`，首次下载构建依赖，随后复用。已有依赖可用 `--dependency-prefix` 指定。产物 `build/qmt-adapters/runtime` 包含 `ParserQmtProxy.dll`、`TraderQmtProxy.dll`、`QmtProxySdk.dll` 和运行所需的依赖 DLL。

部署到 Windows 的策略工作目录时，将两个插件分别放进 `parsers` 和 `traders`，将构建输出的 `runtime` 加入启动环境的 `PATH`。在 WT 在线配置中登记这两个模块。

```python
config['parsers'] = [dict(active=True, id='qmt_market', module='ParserQmtProxy', code='SSE.510300', proxy=client_config_values)]
config['traders'] = [dict(active=True, id='qmt_trade', module='TraderQmtProxy', proxy=client_config_values,
                          binding_id=binding_id, state_db=state_db, savedata=True, writes_enabled=False)]
```

`client_config_values` 是配对客户端 JSON 的内容，`binding_id` 是 Proxy 登记的账户绑定，`state_db` 是该交易通道自己的 SQLite 状态文件。以上字段由宿主在运行时读取。账户和交易权限通过 Proxy 配对管理。回测配置无需这两个插件。Parser 的 code 支持以逗号分隔的合约列表。

Linux x64 同进程使用 Python 历史 SDK 和原生插件时，在导入 Python `grpc` 或创建 `WtEngine` 之前，用 `ctypes.CDLL` 加载构建出的 `libQmtProxySdk.so`，并保留句柄。这样原生 Protobuf 在插件装载之前完成初始化。

## 注册 CTA 历史加载器

应用先把 `src/QmtAdapters` 和生成的协议桩加入 Python 模块搜索路径。安装 `src/QmtAdapters/proxy/requirements.txt`，再执行 `python -B src/QmtAdapters/proxy/generate.py --output <stubs>`。已有配对的客户端材料通过 `sdk.python_client.Client` 读取。

```python
from history.bars import HistorySource
from history.wtpy_loader import QmtHistoryLoader
from sdk.python_client import Client

sdk = Client(client_config_path)  # 客户端 JSON 文件路径
history = HistorySource(sdk)
loader = QmtHistoryLoader(history, preload_start, preload_end, as_of=preload_cutoff)
engine.set_extended_data_loader(loader)
```

实盘 `WtEngine` 和回测 `WtBtEngine` 的注册方式相同。策略照常调用 `ctx.stra_get_bars(code, 'd1', 60, isMain=True)`。在管理器的「对外接入与证书」中给客户端授予历史下载权限后，Proxy 会对配对允许下载的周期自动补数。只查终端已有历史时，使用未授予补数权限的客户端证书。观衡行情也沿用这套配置，授权操作见 [SDK 客户端登记](../src/QmtAdapters/sdk/README.md)。如果 WT 直接返回自己的短缓存，本次调用不会触发外部查询，预加载区间应覆盖策略所需的历史。

预加载区间为带时区的半开区间。在线给 `preload_cutoff` 传入返回当前交易时钟的函数，回测给它传入回放区间的最后可见时刻，原生回放器负责随回放推进交付预载数据。WT 回调只带合约、周期和 feeder。可继续用 `stra_get_bars(..., isMain=True)` 注册 CTA 主周期。动态要求足够根数的逻辑使用同一份查询接口：

```python
result = history.get_bars(context, 'SSE.ETF.510300', 'd1', 60, history_start=preload_start)
if result.complete:
    closes = [bar.close for bar in result.bars]
```

策略需要指定复权方式时可使用区间查询。预加载失败时可检查 `loader.failures`。每个进程单独创建客户端，等引擎和回调结束后调用 `sdk.close()`。查询范围、返回值和短缓存示例见[系统设计](system-design.md)。

## 观衡监控及回测归档

按上方快速部署启动观衡。要在页面读取 WT 监控，将 `guanheng.local.json` 的 `native_wt_monitor_config` 指向私有 JSON，字段为 `endpoint`、`group_id`、`loginid`、`password`。也可用环境变量 `GUANHENG_NATIVE_WT_MONITOR_CONFIG` 指定路径。独立启动并交给观衡观察的旧策略组沿用 WtMonSvr 原登记。通过观衡首次启动 CTA 或 HFT 示例时，按下文「从观衡运行策略」开启控制，页面会自动登记绑定组。`endpoint` 使用本机地址，例如 `http://127.0.0.1:8080`。观衡系统状态页展示该组的进程、策略和已登记通道。已登记通道代表配置范围，通道连通性仍由 WT 的回调确认。

同机手工配置可使用管理器「对外接入与证书」给出的观衡配置片段。`qmt_account_pair_dir` 指向对应业务配对目录，账户直查从该目录核验当前路由，使用行情的 `qmt_market_client_config`。同机自动接入无需填写这些字段。

既有异机部署可以继续使用独立采集器发布的账户快照。用上面的生成命令准备公开协议模块，两台机器无需共享服务端配对。以下文件路径使用绝对路径。

| 环境变量 | 值 |
| --- | --- |
| `GUANHENG_QMT_CLIENT_STUBS` | 公开协议生成目录 |
| `GUANHENG_QMT_MARKET_CLIENT_CONFIG` | 行情客户端的 mTLS JSON |
| `GUANHENG_QMT_MARKET_CAPABILITIES_FILE` | 只含 `operations` 与 `calendar_coverage` 的 JSON，值来自当前 Proxy 的行情能力登记 |
| `GUANHENG_ACCOUNT_SOURCE` | `qmt_proxy` |
| `GUANHENG_QMT_ACCOUNT_SNAPSHOT_FILE` | 账户采集器的输出文件 |

行情能力 JSON 示例为 `{"operations":["GetSnapshot","QueryBars","GetTradingDays"],"calendar_coverage":{"SH":[20240101,20261231],"SZ":[20240101,20261231]}}`。日期须匹配服务端真实覆盖。同机运行时，观衡可从 `qmt_market_pair_dir` 下的 `proxy.json` 读取能力，从 `sdk/` 加载协议桩。回测和行情共用这套桩，也可以用 `qmt_client_stubs` 单独指定桩目录。异机运行时请同时提供公开能力文件和桩目录。

既有异机快照部署中，在观衡所在机器运行以下采集命令。`observer-account.json` 仅包含管理员提供的 `binding_id`、`source_id` 和 `account_environment`（`simulation` 或 `live`）。`--output` 与 Web 的账户快照路径一致。

```text
python -B src/QmtAdapters/examples/account_monitor.py --standalone --stubs <协议模块目录> --account-profile <observer-account.json> --client <账户客户端配置> --output <账户快照路径>
```

策略页显示 WtMonSvr 策略组登记和原版策略成交发布。交易记录页同时展示券商账户委托、成交和原版策略成交，两处保留各自来源。工程中的 CTA、HFT 和八 ETF 回测默认写入 `build/backtests/<策略名>/<运行编号>/`，成功后才出现在观衡回测页。观衡直接读取 WT 的原始 CSV，也可读取已有的归档。要更换公共根目录，在启动回测和观衡的环境中设置同一个绝对路径 `GUANHENG_BACKTEST_ARCHIVE_ROOT`。单独运行原版 wtpy 时，也可将观衡指向已有的 `outputs_bt` 目录。

### 独立运行目录的配置

用 `--config` 指定观衡读取的私有 `guanheng.local.json`，后续配置都写入同一文件。省略 `--config` 时，观衡读取进程工作目录下的 `guanheng.local.json`。配置中的数据路径填写绝对路径。升级已有部署时继续使用原数据和配置路径。

快速部署在首次运行时生成 `build/guanheng/guanheng.local.json`，已填好策略入口、回测目录、协议桩和自选目录。前端发布在 `build/guanheng/dist`。配置更改后重启观衡。下文手动执行 uv 时，未全局安装可在 PowerShell 先执行 `$env:Path = "$PWD\build\deploy-tools\uv\Scripts;$env:Path"`。

| 配置字段 | 用途 |
| --- | --- |
| `security_catalog_file` | 证券搜索目录文件，按下文生成或沿用上次发布的文件。缺失时按代码、简称或拼音搜索会返回 503。 |
| `observation_root` | 市场观察采集程序发布的目录。必须先完成目录初始化，已有数据可直接沿用。 |
| `backtest_archive_root` | 报告读取和页面新建回测共用的目录。沿用既有归档时填原目录，全新部署可先创建空目录。 |
| `strategy_root` | 包含 `strategy_v1_wtpy`、`wtpy_demos` 和 `backtest_paths.py` 的目录，例如 `D:/wondertrader/strategies`。从源码启动可省略。 |
| `strategy_registrations` | 已登记策略的 `strategy_id`、`strategy_version` 和 `display_name` 列表。WT 停止时仍可展示登记项。在线运行和持仓仍以 WT 的发布为准。 |

重启观衡后，先搜索一只证券并查看快照和日线，再打开市场观察图表、策略列表和一份既有回测报告。策略清单与实际启停分开验证，后者仍需要正确配置的 WtMonSvr。

行情页的分时、1 分 K 和 5 分 K 默认显示当天，休市日显示最近一个交易日。分钟 K 线可以切换到近 5 或 20 个交易日，也可以在图上用滚轮缩放，缩到当前范围之外时加载更长区间。「更早」和「较新」按所选交易日数翻页。交易日由 QMT 提供。Proxy 先查 QMT 已缓存的 K 线，遇到缺口且客户端和周期都有下载权限时，自动下载再查询。仍缺失的日期留在查询窗口里。

## 原版策略示例

[CTA 和 HFT 实盘引擎与回测示例](../strategies/wtpy_demos/README.md)各自共用一份策略。在线从本机部署配置接入 QMT Proxy，回测样本随示例提供。

### 观衡的自选与市场观察

行情页顶部的证券搜索读取本地证券目录。`init.cmd` 或 `setup.cmd` 首次运行时，优先用 BaoStock 最近一个有数据的交易日生成带拼音的沪深股票、ETF 和指数目录，失败后尝试东方财富。已有目录或自定义设置会保留。两个来源都失败时，安装会提示搜索不可用，可在网络恢复后重跑 `setup.cmd`。手工刷新默认目录可用以下命令。

```powershell
.\build\guanheng\.venv\Scripts\python.exe -I -B scripts/build_security_catalog.py --source baostock --output build/guanheng/security-catalog.json
```

用 `start-guanheng.cmd` 启动时自动读取默认目录。自定义位置才需在观衡配置文件中把 `security_catalog_file` 设为生成文件的绝对路径。刷新后重启观衡。用 `/v1/ui/securities/search?query=510300` 检查是否返回沪深 300 ETF，再查看该证券快照和 K 线。目录只用于搜索，报价仍取自 QMT。

若来源断开且生成失败，可以沿用已有证券目录。没有目录的新部署可以先启动观衡、查看策略清单和运行本地示例回测，证券搜索等目录生成后再验证。

行情页的自选列表使用 `GUANHENG_WATCHLIST_ROOT`。在 Windows 本地盘上先建好专用目录，再把绝对路径传给 Web 进程。市场观察页另读 `GUANHENG_OBSERVATION_ROOT`，应指向观察任务发布的目录，内含 `catalog_meta.json`、`state.sqlite3` 和 `datasets`。升级已有部署时复用原数据目录。

首次部署若要采集观察指标，在私有 JSON 中填写 `data_root`，其绝对路径与 Web 配置的观察目录一致。从 `apps/guanheng` 执行下面的命令。单轮采集会登记随包指标定义，再运行启用的数据源任务。持续更新使用同一配置运行 `--daemon`。

```powershell
uv run --locked --no-dev --extra qmt-market --extra observation-collection guanheng-observation --once --config D:/wondertrader/build/guanheng/observation.json
```

Web 重启后，访问 `/v1/ui/market-observation/catalog` 核对指标目录，访问 `/v1/ui/market-observation/updates` 查看采集状态。目录可读只说明指标已登记，具体指标的覆盖日期和行数取决于采集结果。QMT 证券行情页可以独立使用。

## 验证入口

```text
python -B -m pytest -q tests/integration/qmt_cpp_adapters/test_paper_broker.py
python -B -m unittest discover -s tests/integration/qmt_cpp_adapters/mock_qmt -p test_contract.py
python -B -m unittest discover -s tests/integration/guanheng -p test_native_wt_monitor.py
python -B -m unittest discover -s tests/tools -p test_qmt_manager_build.py
python -B tests/integration/qmt_cpp_adapters/wtpy_native_history.py --output <新目录>
```

历史探针需要在 Windows 或 Linux x64 安装官方 `wtpy==0.9.9.3` 和 Proxy 的 Python 依赖。它校验 WtPorter、WtBtPorter 与 pip wheel 的摘要，并以本机 mock 核对空缓存、磁盘短缓存、内存短缓存及显式补齐。Windows 运行以下探针时使用 `build/wtpy/Scripts/python.exe`。Linux x64 可用 Python 3.12 创建虚拟环境，在工程根目录执行 `uv pip install --overrides scripts/project_support/wtpy-overrides.txt -r scripts/project_support/wtpy-requirements.txt`。独立插件回归可使用 `adapters --regression-probes` 后运行 `tests/integration/qmt_cpp_adapters/plugin_rpc.py`。

Linux x64 用下面的命令在同一个原版 CTA 进程核对 Parser、Trader 和 Python 历史加载器。替身模拟首次持仓查询失败，验收重试就绪、混合合约表下的 ETF 订阅和日线读取。

```sh
python -B tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py \
  --library build/qmt-adapters/libTraderQmtProxy.so \
  --parser-library build/qmt-adapters/libParserQmtProxy.so \
  --sdk-library build/qmt-adapters/sdk/libQmtProxySdk.so
```

Windows 使用同一探针时，将三个库参数指向同一套 `runtime`，用装有 wtpy 和 Proxy 测试依赖的解释器运行。

```powershell
$runtime = (Resolve-Path build/qmt-adapters/runtime).Path
python -B tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py --library "$runtime/TraderQmtProxy.dll" --parser-library "$runtime/ParserQmtProxy.dll" --sdk-library "$runtime/QmtProxySdk.dll"
```

同目录重复运行 `adapters` 会先生成完整的 DLL 目录，再替换 `runtime`。隔离测试覆盖了再次打包时清掉上一套依赖及构建失败时保留上一套运行包。发布前在目标 Windows x64 环境连续构建两次，再运行原版 CTA 联测。实际终端验收使用只读配对，分别核对历史查询、Trader 就绪、资金和持仓，以及交易回报流心跳。离线回归的覆盖范围见 [mock 测试说明](../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)。

### 从观衡运行策略

快速部署已指定 wtpy 解释器。若手动部署且未指定，页面回测默认使用启动观衡的 Python。如果该环境已经安装可用的 wtpy，直接启动观衡就能共用这个解释器，策略脚本无需配置路径。

如果观衡和 wtpy 使用不同的 Python，在 `--config` 指定的同一文件中填入装有 wtpy 的解释器绝对路径。按工程根目录的示例启动时，修改 `build/guanheng/guanheng.local.json`。所有页面回测共用这一项。

```json
{
  "backtest_python": "D:/wondertrader/build/wtpy/Scripts/python.exe"
}
```

观衡启动时读取配置文件。文件放在其他位置时，可用 `guanheng-console --config D:/config/guanheng.json` 选定。已有部署的 `GUANHENG_WTPY_PYTHON` 仍然有效，文件里的同名用途字段优先。将 `backtest_python` 设为 `""` 可明确切回观衡自身的解释器。

八 ETF 回测还需要 QMT 历史客户端和协议桩。可以在同一文件填写 `qmt_market_client_config` 和 `qmt_client_stubs` 两个路径，客户端需要历史 K 线和沪深交易日历权限。

打开本机观衡的「回测记录 → 新建回测」，选择策略和起止日期，点击「运行回测」。CTA 和 HFT 示例使用随包历史样本，默认日期取自对应示例，八 ETF 使用配置的 QMT 历史源。完成后页面自动打开本次资金和成交报告；刷新任务页面可以继续查看进度。失败时按页面给出的任务编号在归档根的 `.jobs/<编号>/run.log` 查看引擎日志。

需要从策略页启停时，在 `GUANHENG_NATIVE_WT_MONITOR_CONFIG` 指向的本机私有 JSON 中加入 `"allow_group_control": true`。保留原有的组名、端点和登录凭据，既有策略组仍可按原登记启停。CTA 和 HFT 示例支持从策略清单选择入口和参数，在确认启动时自动登记。打开「策略」，核对组名和终端绑定的账户，在页面确认启动或停止。进程状态由监控重新查询，交易就绪仍以 WT 的通道回调为准。每组的所有策略随该进程启停；需要独立启停的策略应各自运行在独立组中。当前观衡实例控制其配置的一个组。缺省监控配置只允许查看。

CTA 和 HFT 的 `strategy.json` 与策略入口同目录。声明 `backtest` 或 `online` 才提供相应模式，`entry` 省略时分别使用 `runBT.py` 或 `run.py`。参数类型可从默认值推断，显式 `type` 优先。页面修改只对本次运行生效。两个示例各接收一个交易标的；基准列表随启动参数保存，供业绩对比使用。回测还会把生效设置写入结果目录的 `run-settings.json`。

在线启动需要本机 WtMonSvr 和允许控制的绑定组。新登记使用启动观衡的 Python，工作目录为策略目录。选择策略并确认后才写入 WatchDog。运行中的组不能切换参数，未由观衡创建的同名登记会保留。CTA 和 HFT 示例都需要在对应策略目录配置 online.local.json，默认只读。

八 ETF 的回测与在线启动也使用策略清单。它固定八个交易标的，可以调整策略资金和每笔预留费用。在线入口使用 QMT 插件，首次部署先按[八 ETF 策略说明](../strategies/strategy_v1_wtpy/README.md)准备私有配置。观衡与 wtpy 分开安装时，可在观衡配置中的 `online_python` 指定 WatchDog 使用的解释器。

## 本地仿真券商

在新建业务网关时选择「Proxy 本地仿真撮合」，或在该实例的「交易路由与账本」切换。此路由使用本机的 `trade_paper.sqlite3` 管理资金、持仓和委托，从 QMT 获取行情、历史和证券资料。WT Trader 使用该实例的 `binding_id` 和客户端凭据。内置客户端默认为只读，需要本地仿真下单时，在「对外接入与证书」中单独授权策略客户端。

重新启动沿用 SQLite 中的现金、持仓、未完成委托和回报游标。初始资金和最低佣金以人民币元填写，佣金率和股票卖出印花税率以万分比填写。点「保存参数」保存配置，初始化已有账本时须单独执行重置。重置前先停 WT 策略和 Proxy，在「交易路由与账本」核对参数，点「归档并重置仿真账本」。管理器把旧账本备份到配对的 `.manager/`，用确认的参数启用空账本。QMT Agent 可以继续运行，重新启动 Proxy 和 WT 后沿用原连接地址、证书和账户绑定。旧回报游标失效。若 WT Trader 提示 `QMT report gap; restart WT`，它已自动清除旧游标，再启动一次 WT 即可从新账本核对资金和持仓。

撮合范围为沪深主板 A 股和沪深 ETF 的人民币限价单。下单先用 QMT 核验证券、最小价位和交易日；配对内的沪深日历须覆盖运行日期。采用上海时间，只在连续竞价时段受理新单、以新到的对手盘口撮合。价格优先，同价按受理顺序，可部分成交。买单冻结限价本金及费用，卖单冻结可卖份额。默认 T+1，可在设置中指定适用 T+0 的 ETF。剩余当日委托收盘撤销，停机跨日由下次启动补做。行情断开期间保持挂单，恢复后从新报价继续。成交价格受可见盘口深度约束，不模拟交易所队列、集合竞价及涨跌停排队。持仓估值优先使用查询时可取得的行情快照，行情不可用时沿用最近成交估值。
