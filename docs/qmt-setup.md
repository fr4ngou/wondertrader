# QMT 接入、观衡部署与验证

组件关系见[系统设计](system-design.md)，源码入口见[系统模块与源码索引](extension-modules.md)。

## Windows 快速部署

准备 Git、CPython 3.12 x64（含 pip 和 venv）。编译原生插件还要装 Visual Studio 2022 或更新的 Build Tools，勾选「使用 C++ 的桌面开发」。首次部署时在工程根目录运行以下命令。

```powershell
.\scripts\init.cmd
```

`init.cmd` 顺序运行安装和构建，任一阶段失败都会停止。初始化只准备工程运行环境。配对和 Agent 安装在管理器里手动完成。

1. 运行 `.\scripts\start-qmt-proxy.cmd`。在管理器中新建一个业务主通道，将初始交易路由选为「Proxy 本地仿真撮合」。参考端口为 `18443`。确认 QMT 的实际安装目录并填写本机资金账号。仿真资金可在「交易路由与账本」中查看。
2. 需要全推采集时，在 QMT Proxy 管理器再建一个全推行情网关，使用独立模型名和端口，例如 `18444`。此实例只读，无需资金账号、合约表或原生插件。详见[全推采集与盘后归档](qmt-market-collection.md)。
3. 在 QMT 中分别创建并编译对应的 Python 模型，保存后关闭编辑器。在管理器中选中各自的实例，安装 Agent 并启动 Proxy，再回 QMT 运行对应模型。确认每个实例都已握手。[Agent 安装与握手](#在-qmt-电脑上部署并确认握手)
4. 在观衡宿主运行 `.\scripts\start-guanheng.cmd`，在启动器点击「打开观衡 Web」。进入「运维 → 系统管理 → 上游网关连接」登记业务只读连接，按需另增全推只读和策略交易连接。核验并激活后从启动器重启 Guanheng Server。普通业务地址为 <http://127.0.0.1:18120/>。

同机部署也需要显式登记连接。分机时，前置机仅需下文的 QMT Proxy 发行包，观衡宿主负责构建和部署 WT 原生组件。初始化如已生成 `build/contracts.json`，可在观衡侧用作全推采集白名单。省略白名单时从全推 Proxy 的 `ListInstruments` 取得证券范围。

需要分步安装、更新或验证时可使用下面的命令。

- `setup.cmd` 自动找 Python 3.12，安装工程专用 uv 及策略、观衡与前端依赖，生成协议桩和首次运行配置。本机 Node.js 不满足前端依赖时，自动从官网获取 Node.js 22.22.2 Windows x64 并核对 SHA-256。工具放在 `build/deploy-tools`，不用切换系统默认 Python，也不用提前安装 py 或 uv。策略和观衡安装 Python 依赖时优先使用显式设置的 uv 源，其次沿用 pip 的公开 HTTPS 源（如阿里云）。观衡仍核对锁文件中的版本和哈希。QMT Proxy 首次构建优先用本机 pip 的公开 HTTPS 源，下载失败后重试 PyPI。Proxy 的 wheel 仍按锁文件校验，后续构建优先复用已验证的本地文件。
- `build.cmd` 构建 QMT Proxy、[WT 原生运行包和工程版 wtpy](wt-native-build.md)，发布观衡前端，初始化监控和服务配置。单独更新可用 `build.cmd qmt-proxy`、`build.cmd native`、`build.cmd guanheng`。更新前先停止相关进程，退出托盘启动器。拉取代码后如果依赖或协议有变动，先重跑 setup。
- `build.cmd check` 可选。检查管理器、观衡配置、两个样本回测和原生插件 mock。无需登录 QMT，不连接柜台，不启动在线策略。样本结果用临时目录。

日常使用分别启动 Proxy 管理器和观衡启动器。分机部署在各自宿主执行对应命令。

```powershell
.\scripts\start-qmt-proxy.cmd
.\scripts\start-guanheng.cmd
```

QMT Proxy 管理器按实例设置启动网关。观衡使用 Windows 原生启动器，只守护 Guanheng Server。启动器不占用端口，Server 默认监听本机 18120。兼容入口 `start-guanheng-manager.cmd` 和 `start-wt-monitor.cmd` 均打开启动器。WtMonSvr 默认端口为 8080，启停和端口设置在观衡 Web。

### 启动观衡基础服务

服务端只需维护 `build/guanheng-manager/guanheng.json`。初始化会自动准备 WT 登录材料、市场观察和 Writer 的运行文件。修改端口用启动器，其他设置在 Web 中保存。旧机器升级请先停止策略、回测与基础服务，再从托盘退出。首次切换到工程版 wtpy 请依次运行 `scripts/setup.cmd`、`scripts/build.cmd` 和 `scripts/build.cmd check`。已安装匹配运行包时，单独更新观衡可用 `scripts/build.cmd guanheng`。此操作保留 QMT Proxy 配对和观衡连接。

启动器默认只启动 Guanheng Server。系统管理的「运行总览」支持一键启停和逐行启停。启动时跳过未启用、缺配置的项目。采集需要全推只读连接和 `scripts/build.cmd native` 生成的插件。休市时采集调度就绪即可。市场观察就绪表示进程心跳正常，各数据源的采集结果请在观衡 Web 查看。详见[观衡管理器说明](../apps/guanheng_manager/README.md)。 单停 Server 时三个服务继续运行，恢复后重新接管。完整停机请先在 Web 停止基础服务再退出启动器。

### QMT Proxy 管理窗口断开时

使用 Windows 自带的 Edge 时，同一份部署中，观衡 Web 系统管理和 QMT Proxy 管理器各复用一个应用窗口。再次运行启动脚本、双击托盘图标或右键选择「打开」会恢复已有窗口，保留当前页面。关闭窗口后，后台服务继续运行，下次打开才新建窗口。没有 Edge 时使用默认浏览器，标签页由浏览器管理。

右键单击 Windows 托盘图标，选择「退出」，点「确定」后管理器会停止自己管理的全部服务，确认停止后再退出。点「取消」保持原状。

- QMT Proxy 管理器会停止全部受管业务和全推实例，客户端连接会断开。网页里的「退出管理器」执行相同操作。只想停一个实例时，在该实例点「停止」。QMT 终端和里面运行的 Agent 需单独管理。
- 观衡 Web 系统管理会先核对策略、回测和归档，再停止行情采集、市场观察、观衡 Web 和 WtMonSvr。退出观衡不会关闭 QMT Proxy 或 QMT 终端。

如果有服务未能停止，管理器会保留托盘并提示原因。核对剩余服务后可再次选择「退出」。

控制台每 3 秒刷新一次。请求失败或状态过期后，页面隐藏旧状态和实例操作，显示上次成功刷新的时间。若点击「停止」后提示结果未知，请等重新连接并核对实例状态。页面只重试读取，不会重发操作。管理器重启后，旧窗口可能仍指向原端口。请从托盘打开新窗口，托盘中找不到管理器时再运行 `scripts\start-qmt-proxy.cmd`。

启动器会保留一个监护进程。管理后台就绪后异常退出或 HTTP 服务线程终止时，监护进程在 60 秒内最多重试 3 次，依次等待 1、2、4 秒。恢复时跳过「随管理器启动」，接管仍在运行的实例。主动退出、唤醒已有窗口和首次启动失败不会触发重试。若监护进程也被终止，需要手动重新启动。

在管理器运行目录查看 `manager-lifecycle.log`。其中 `exit_requested` 记录网页、托盘等退出来源，`unexpected_exit` 记录异常退出的进程号、退出码和重试间隔，`recovery_limit` 表示已停止重试。初始化错误另见 `manager-startup-error.log`。

### 登记上游网关

1. 在 QMT Proxy 管理器选择对应网关，打开「对外接入与证书」。分机时填写监听地址、观衡宿主实际访问的 DNS 名称或 IP 及端口，保存并重启 Proxy。由部署人员配置允许访问的主机。
2. 在观衡 Web 系统管理「上游网关连接」选择用途，点击「生成或查看 CSR」。业务只读和策略交易分别向业务网关申请，全推只读向全推行情网关申请。三组连接使用独立凭据。
3. 在 QMT Proxy 管理器点击「签发客户端证书」，粘贴 CSR 并核对授权。将签发的客户端证书、CA 公钥证书和访问地址填回观衡 Web 系统管理。通过独立渠道核对 CA 的 SHA-256 指纹，点击「核验并激活」。私钥留在各自的机器。同机可选择「同机快捷接入」，在观衡端使用签发目录中的 `client.json`、`ca.pem`、`client.pem`、`client.key` 接入，管理器会派生本地 `client.id`。
4. 点击「探测运行状态」核对角色、Agent 和路由状态。轮换时创建新的 CSR，签发、激活并重启使用该连接的服务，确认使用新凭据后撤销旧证书。普通配置导出不包含私钥。

观衡 Web 使用业务只读连接统一查询行情、资金、持仓、委托和成交。账户四项分别缓存，3 秒后在后台刷新，到 10 秒仍未刷新时该项失效。切换路由或重置仿真账本时丢弃旧代结果。页面会在身份确认后重新读取。无需部署独立账户采集进程。

观衡的 `build/guanheng/.venv` 与策略、监控共用的 `build/wtpy` 都由同一个 Python 3.12 创建，依赖各自隔离。策略使用 pandas 2.2.3、NumPy 1.26.4 及包含本仓库原生库的 wtpy 0.9.9.3+gh 版本。不要用 pip 从 PyPI 覆盖安装 wtpy。QMT 内置 Agent 仍使用券商终端自带的 Python。

如已存在旧版 Python 的 `build/wtpy`，先停止相关进程并将此子目录改名保留。受管部署自动选择工程内的 wtpy 解释器。非标准安装位置可将 `QMT_MANAGER_PYTHON` 设为 3.12 的 python.exe 绝对路径。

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

Agent 源码或 Python 协议更新后，可在「QMT Agent 与配对 → 原地更新配对」升级已有实例。先停止该实例的 Proxy 和 QMT 中的同名模型，并关闭模型编辑器。确认更新后，管理器重新生成配对目录内的 `strategy.py` 和 Python 协议桩，旧文件保存在配对目录的 `.manager/pair-backup-*/previous`。实例身份、证书、权限、交易路由和账本继续沿用，观衡可继续使用已有连接。随后点击「安装 / 更新 QMT Agent」覆盖终端模型，再启动 Proxy 并运行该模型核对握手。安装按钮本身只复制当前配对的脚本。

如果协议字段也变了，使用工程单独生成的协议桩或 C++ `QmtProxySdk` 的客户端也需要重新构建。调整账户绑定或将旧固定范围升级成动态范围，仍按相应能力重新生成配对。

## 在 QMT 电脑上部署并确认握手

1. 在安装 QMT 的 Windows x64 电脑上进入生成的运行目录，或把 ZIP 解压到独立目录。管理器需要 CPython 3.12 x64（安装时包含 venv 和 pip，界面采用本机环回 HTTP 服务 + Edge `--app` / 浏览器与 Win32 系统托盘，无需安装 Tcl/Tk）。QMT 配套的 3.6.8 解释器用于采集终端 SDK 信息。
2. 在运行目录执行 `.\Start-QmtManager.cmd --check`。它用包内 wheel 准备本地环境并检查启动依赖，无需启动或登录 QMT。检查通过后，运行 `.\Start-QmtManager.cmd` 打开多实例管理器。配置了 Windows 登录自启时，登录任务会直接启动管理器并驻留托盘。
3. 通过「+ 新建实例」创建业务主通道或全推行情网关。业务通道可在「交易路由与账本」切换本地仿真（`trade_paper.sqlite3`）或直连 QMT 柜台（`trade_qmt.sqlite3`）。切换前先停止在线策略，切换后重新核验交易身份并确认启动。全推网关仅承担行情推流和历史查询。升级时沿用有效配对，封存旧采集登记。旧固定范围配对要使用动态订阅时须新建全推配对并安装新模型。详见[采集交接](qmt-market-collection.md#旧版采集交接)。
4. 创建配对前核对本机 QMT 安装目录，`C:\gjzqqmt` 只是默认路径。业务实例要填本机 QMT 资金账号，`000000` 仅为占位提示。全推实例不填账号。生成配对时，`strategy.py` 保存在配对目录，安装时才写入 QMT 模型目录。登录对应 QMT 后，在「模型研究」中新建与实例同名的 Python 模型，保存、编译并关闭编辑器。更新现有模型前先停止该模型并关闭编辑器。回到管理器对应实例的「QMT Agent 与配对」，点击「安装 / 更新 QMT Agent」，并在四步核验条中确认目录、模型和脚本一致。握手在下一步核对。
5. 在管理器顶部启动 Proxy（支持开启「随管理器启动」与「崩溃自动拉起守护」），在 QMT 中打开刚安装的同名模型，用终端内置 Python 运行。回到「运行与拓扑」，分别确认 **Proxy 运行中**和 **QMT Agent 已握手连通**。如果一直等待握手，先核对 QMT 实际运行的模型名，以及安装的 Agent 和当前 Proxy 是否来自同一配对。

QMT 业务和全推 Agent 在初始化前核对解释器登记的模块名、内建加载器和导入来源。QMT 预加载的内建模块支持类和实例两种加载器形式，文件路径可以为空。校验通过后，Agent 初始化并连接对应的 Proxy。更新管理器并重新打开后，分别对业务和全推实例执行「原地更新配对」和「安装 / 更新 QMT Agent」，重新运行两个模型，确认两路均显示「QMT Agent 已握手连通」。

报错 `memory Agent requires a real interpreter builtin` 时，记录模块名（如 `_struct`、`_sha256`）、括号内的检查项和异常栈。`file location` 表示模块带有实际文件路径，或导入规格将来源标记为文件。

启用盘前复权因子同步时，确认全推实例已登记「复权因子」能力。旧全推配对缺少这项能力时，生成新全推配对、安装对应的采集 Agent，然后更新观衡的全推只读连接。业务配对和交易权限沿用原配置。详见[盘前复权因子](qmt-market-collection.md#盘前复权因子)。

业务和全推各自发布握手状态。**等待握手**表示尚未首次连通，**握手已断开**表示通道已失联或工作线程已停止。**状态未知**表示管理器没有拿到本次启动的有效观测。此时先查看该实例的 `.manager/proxy.log`，核对握手与状态发布记录，不必直接重装 Agent。

Proxy 每 5 秒刷新状态，发布失败会重试。管理器可用同一进程、同一启动标识、20 秒内的本机快照核对握手。默认状态目录里上次的 `status.json` 缺失或无法解析时，Proxy 会核对当前指针、配对配置摘要与目录归属，保留实例标识并重新采样。指针损坏或归属不明时不会覆盖原记录。握手成功仅说明 Proxy 和 Agent 已连通，是否订阅全推和收到 Tick 需另行核对。

异机 WT 客户端还需配置可访问的监听地址并登记客户端证书，见[SDK 使用说明](../src/QmtAdapters/sdk/README.md)。多版本 Python 的选择和升级时如何保留配对，见[随包部署说明](../src/QmtAdapters/distribution/README.txt)。

> **客户端权限与本机管理凭据安全边界**
>
> - **证书默认只读**。观衡 Web 和行情采集分别使用独立只读证书。需要交易权限的 WT 策略使用专用证书，单独授权。全推网关不允许签发可写证书。
> - **管理器运行时凭据隔离**：已驻留管理器通过单次启动票据（有效期 60 秒）唤醒，本机环回端口与管理 Token（`.manager-server-<hash>.json`）存放在当前登录用户的私有目录（Windows 为 `%LOCALAPPDATA%\Guanheng\QmtProxyManager`，POSIX 为 `0600` 权限目录），依赖操作系统用户目录 ACL 与本机其他账户隔离。
> - **同用户部署**只能按目录隔离凭据。需要操作系统强制隔离时，使用独立服务账户和目录访问控制。

## 构建 WT 原生运行包

完整构建已包含下列步骤。仅重建 WT 时，先完成 setup 并停止使用原生库的进程。Windows x64 构建机需要 Python 3.12 x64 和 Visual Studio 2022 或更新的 C++ Build Tools（桌面 C++ 工作负载）。

```powershell
.\scripts\build.cmd native
```

构建目录为 `build/wt-native`，首次下载构建依赖，随后复用。`runtime` 包含 QuoteFactory、Porter、Reader、Writer、QMT 插件、SDK 和依赖库。配套 Wheel 自动安装到 `build/wtpy`。只构建观衡需要的组件可使用 `build.cmd native-core`。详见[原生构建说明](wt-native-build.md)。

受管在线策略自动准备插件目录。手工部署到独立 Windows 策略目录时，将两个插件分别放进 `parsers` 和 `traders`，将同一套 `runtime` 加入启动环境的 `PATH`。在 WT 在线配置中登记这两个模块。

```python
config['parsers'] = [dict(active=True, id='qmt_market', module='ParserQmtProxy', code='SSE.510300', proxy=client_config_values)]
config['traders'] = [dict(active=True, id='qmt_trade', module='TraderQmtProxy', proxy=client_config_values,
                          binding_id=binding_id, state_db=state_db, savedata=True, writes_enabled=False)]
```

`client_config_values` 是配对客户端 JSON 的内容，`binding_id` 是 Proxy 登记的账户绑定，`state_db` 是该交易通道自己的 SQLite 状态文件。以上字段由宿主在运行时读取。账户和交易权限通过 Proxy 配对管理。回测配置无需这两个插件。Parser 的 code 支持以逗号分隔的合约列表。

Linux x64 同进程使用 Python 历史 SDK 和原生插件时，在导入 Python `grpc` 或创建 `WtEngine` 之前，用 `ctypes.CDLL` 加载构建出的 `libQmtProxySdk.so`，并保留句柄。这样原生 Protobuf 在插件装载之前完成初始化。

## 注册 CTA 历史加载器

观衡启动的 CTA 示例和八 ETF 已在 `engine.init` 前准备交易日历并调用 `engine.set_extended_data_loader(loader)`。策略继续调用 `stra_get_bars`，不需要自行计算日期或配置额外配对。业务客户端应具备 `QueryBars`，本地归档完整时可离线回测。

更新原生代码前停止在线策略、回测和基础服务，退出启动器。核心版和全量版均包含区间 Reader。在工程根目录执行以下命令。

```powershell
.\scripts\build.cmd native
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\wtpy_range_history.py
```

- 让 `online.local.json` 的 `parser_library` 指向本次构建的 `build/wt-native/runtime/ParserQmtProxy.dll`。同目录须有 `WtDataStorage.dll` 和依赖库。Linux x64 对应 `libWtDataStorage.so`。独立运行测试可用 `--reader-dir` 指定目录。
- 进程时区使用 UTC+8。CTA 使用行情配置中的 `calendar_file` 生成 WT 假日表，HFT 仍用部署文件的 `holidays`。启动时核对运行包清单和文件摘要。WtPorter 初始化 Reader 时传入加载器。升级时必须同时更新原生库和工程版 wtpy，并重启策略。
- 八 ETF 上线前重新运行 [510300 因子验收](qmt-market-collection.md#复权因子同步)，新凭证同时绑定 Reader 和两个 Porter。缺少 Reader 摘要的旧凭证只有在 WtBtPorter 摘要仍匹配时才可用于离线回测，不能启用新版在线八 ETF。
- 测试在临时目录使用模拟 QMT 分页、压缩 DSB 和真实 wtpy，工作日已有闭合分钟时也验证 DMB。日志中的两次 `m5 first missing bar` 是缺口拒收用例，最后应打印 `PASS`。无真实交易插件。

自定义应用可参考 [CTA 启动入口](../strategies/wtpy_demos/qmt_online.py)。创建 SDK 和引擎后，在策略独立工作目录注册。下面的 `native` 是待交给引擎的配置字典，`calendar` 为已发布的行情日历，`runtime` 为原生运行包目录。

```python
from datetime import datetime
from history.bars import HistorySource, SHANGHAI
from history.wtpy_loader import QmtHistoryLoader, prepare_live_history

prepare_live_history(engine, native, calendar, runtime)
loader = QmtHistoryLoader(HistorySource(sdk), as_of=lambda: datetime.now(SHANGHAI), calendar=calendar)
engine.set_extended_data_loader(loader)
# 将更新后的 native 写入 wt.json，再 engine.init(...) 和 commitConfig()
```

`prepare_live_history` 核验环境并返回 Reader 摘要，写入 `basefiles.holiday` 和 `data.store.module`。旧配置可删除 `data.store` 下的 `range_loader`、`calendar_first`、`calendar_last`。保留原有 `calendar_file`，同一份日历用于生成 WT 假日表和限制 QMT 预取边界。Reader 使用 WT 的交易时段和休市日推算窗口。自定义应用应先核对日历能覆盖策略的预热期。

在线引擎根据 Loader 是否实现 `load_bars_by_range` 自动选择读取方式。仅继承基类占位方法时沿用传统加载方式。传统 Loader 可继续实现 `load_final_his_bars` 与 `load_raw_his_bars`。未注册 Loader 时直接读取本地数据。区间 Loader 必须在 `commitConfig()` 前注册，注册和提交须串行执行。提交后如需更换区间 Loader，请重启策略。

`HistorySource(sdk)` 连接业务 Proxy。Reader 传查询起止时间，`as_of` 在每次加载时取北京时间，限制数据源只能交付已收盘的线。固定窗口加载器仍用同一 Python 注册入口。查询范围和数据优先级见[系统设计](system-design.md#在线-cta-首次取线)。

### 正式 CTA 回测补数

观衡管理的正式 CTA 示例和八 ETF 使用区间 Loader。回测初始化和加载本地数据时无需连接 QMT。管理器已有的 `qmt_market_client_config` 和 `qmt_client_stubs` 一并配置后，回测首次出现缺口时建立只读行情连接。缺少连接配置或远程仍无法补齐时，任务会报告证券、周期和最早缺失的时间标签。

脚本独立运行时，可通过 `GUANHENG_BACKTEST_QMT_CONFIG` 与 `GUANHENG_BACKTEST_QMT_STUBS` 提供相同的客户端配置文件和协议桩目录。完整的本地档案可直接运行。原生 CSV 示例和 HFT 逐笔回测沿用原来的配置。回测补数结果只在内存使用，正式归档仍由采集服务发布。

本地可以用工程版 wtpy 运行模拟回测验收。

```powershell
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\wtpy_bt_range_history.py
```

## 观衡监控及回测归档

在「系统管理 → WT 策略服务」配置受管策略组、部署目录、回测目录与监控端口。详见[观衡部署说明](../apps/guanheng_manager/README.md)。

Guanheng Server 自动按版本生成 `guanheng.local.json`、`collection.json`、`market_data.json` 和监控配置。通过 `GetRuntimeInfo` 获取当前连接的可用能力、账户和路由状态。同机和异机均无需读取前置机的 `proxy.json`、`.manager` 或配对内的 SDK 目录。

单独排查账户问题时，可在本机使用只读诊断脚本。`observer-account.json` 仅包含当前的 `binding_id`、`source_id` 和 `account_environment`。

```text
python -B src/QmtAdapters/examples/account_monitor.py --standalone --stubs <公开协议模块目录> --account-profile <observer-account.json> --client <只读客户端配置> --output <诊断输出路径>
```

策略页显示 WtMonSvr 策略组登记和原版策略成交发布。交易记录页同时展示券商账户委托、成交和原版策略成交，两处保留各自来源。工程中的 CTA、HFT 和八 ETF 回测默认写入 `build/backtests/<策略名>/<运行编号>/`，成功后才出现在观衡回测页。观衡直接读取 WT 的原始 CSV，也可读取已有的归档。在「系统管理 → WT 策略服务」修改回测结果目录后，重启 Server。若还要从命令行运行示例回测，将命令行环境的 `GUANHENG_BACKTEST_ARCHIVE_ROOT` 设为同一绝对路径。单独运行原版 wtpy 时，也可将观衡指向已有的 `outputs_bt` 目录。

### 独立运行目录的配置

以下说明用于独立调试 Web。用 `--config` 指定私有 `guanheng.local.json`。省略时读取进程工作目录下的同名文件。数据路径填写绝对路径。受管部署请在观衡 Web 系统管理发布配置，避免手动修改派生文件。

独立调试请另备配置。受管部署使用 `build/guanheng-manager/guanheng.json`。前端发布在 `build/guanheng/dist`。配置更改后重启观衡。下文手动执行 uv 时，未全局安装可在 PowerShell 先执行 `$env:Path = "$PWD\build\deploy-tools\uv\Scripts;$env:Path"`。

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

受管部署在「系统管理 → 市场观察」点击「刷新证券目录」，默认使用`build/guanheng-manager/cache/security-catalog.json`。独立调试可将 `security_catalog_file` 设为上面生成的目录文件绝对路径。刷新后检查 `/v1/ui/securities/search?query=510300` 的搜索结果，再查看快照和 K 线。此目录用于搜索，采集标的按全推上游返回的目录核验。

若来源断开且生成失败，可以沿用已有证券目录。没有目录的新部署可以先启动观衡、查看策略清单和运行本地示例回测，证券搜索等目录生成后再验证。

受管部署自动使用 `build/guanheng-manager/watchlist` 和 `build/guanheng-manager/observations`，无需再设置环境变量。独立调试 Web 时才需要另行指定自选目录和观察库。

在「系统管理 → 市场观察」保存观察任务参数，在「运行总览」启动或重启市场观察。若需独立排查单次采集，先停止受管的市场观察，再从 `apps/guanheng` 执行以下命令。示例读取初始化生成的默认观察参数，不包含后来在 Web 保存的调整。

```powershell
uv run --locked --no-dev --extra qmt-market --extra observation-collection guanheng-observation --once --config D:/wondertrader/build/guanheng-manager/defaults/observation.json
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

历史探针需要在 Windows 或 Linux x64 按[原生构建说明](wt-native-build.md)安装工程版 wtpy 和 Proxy 的 Python 依赖。它校验 WtPorter、WtBtPorter 与已安装 Wheel 的摘要，并以本机 mock 核对空缓存、磁盘短缓存、内存短缓存及显式补齐。以下命令使用 `build/wtpy` 中的解释器。全量版包含独立插件回归所用的探针。

Linux x64 先按原生构建说明设置运行环境，再用下面的命令在同一个 CTA 进程核对 Parser、Trader 和 Python 历史加载器。替身模拟首次持仓查询失败，验收重试就绪、混合合约表下的 ETF 订阅和日线读取。

```sh
"$PY" -B tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py \
  --library build/wt-native/runtime/libTraderQmtProxy.so \
  --parser-library build/wt-native/runtime/libParserQmtProxy.so \
  --sdk-library build/wt-native/runtime/libQmtProxySdk.so
```

Windows 使用同一探针时，将三个库参数指向同一套 `runtime`，用装有 wtpy 和 Proxy 测试依赖的解释器运行。

```powershell
$runtime = (Resolve-Path build/wt-native/runtime).Path
& .\build\wtpy\Scripts\python.exe -B tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py --library "$runtime/TraderQmtProxy.dll" --parser-library "$runtime/ParserQmtProxy.dll" --sdk-library "$runtime/QmtProxySdk.dll"
```

同目录重复运行 `native` 会先生成完整的 DLL 目录，再替换 `runtime`。隔离测试覆盖了再次打包时清掉上一套依赖及构建失败时保留上一套运行包。发布前在目标 Windows x64 环境连续构建两次，再运行工程版 CTA 联测。实际终端验收使用只读配对，分别核对历史查询、Trader 就绪、资金和持仓，以及交易回报流心跳。离线回归的覆盖范围见 [mock 测试说明](../tests/integration/qmt_cpp_adapters/mock_qmt/README.md)。

### 从观衡运行策略

受管部署默认使用 `build/wtpy/Scripts/python.exe` 启动回测和在线策略。「系统管理 → WT 策略服务」配置监控端口、策略目录、回测目录和策略组。正式 CTA 策略使用 WT 本地实时与历史目录。首次运行八 ETF 前，按全推采集文档准备已归档的原价日线、本地交易日历和复权验收凭证。

**仅独立调试 Web** 时，可在传给 `guanheng-console --config` 的独立配置中指定解释器。例如在测试环境中使用以下字段。

```json
{
  "backtest_python": "D:/wondertrader/build/wtpy/Scripts/python.exe"
}
```

例如运行 `guanheng-console --config D:/config/guanheng.local.json`。已有部署的 `GUANHENG_WTPY_PYTHON` 仍然有效，文件里的同名用途字段优先。将 `backtest_python` 设为 `""` 可明确切回观衡自身的解释器。

独立调试时可在同一文件填写 `qmt_market_client_config` 和 `qmt_client_stubs`。这两个路径由受管部署自动生成。

打开本机观衡的「回测记录 → 新建回测」，选择策略和起止日期，点击「运行回测」。CTA 和 HFT 示例使用随包历史样本，默认日期取自对应示例，八 ETF 和均线／突破示例读取已发布的 WT 本地 DSB。完成后页面自动打开本次资金和成交报告；刷新任务页面可以继续查看进度。失败时按页面给出的任务编号在归档根的 `.jobs/<编号>/run.log` 查看引擎日志。

在「系统管理 → WT 策略服务」登记策略组并核对「允许观衡启停在线策略组」（`allow_group_control`）。新部署默认开启，升级保留原有设置。保存后重启 Guanheng Server。每个独立启停的策略使用独立组。打开观衡 Web 的「策略」，核对预览中的组、策略版本、路由、绑定和账本后确认启动。进程状态与交易就绪分别核实。该开关不修改 QMT Proxy 交易权限。原生控制台登录和旧账号升级见[观衡启动器说明](../apps/guanheng_manager/README.md#登录-wtmonsvr-和登记策略组)。

CTA 和 HFT 的 `strategy.json` 与策略入口同目录。声明 `backtest` 或 `online` 才提供相应模式，`entry` 省略时分别使用 `runBT.py` 或 `run.py`。参数类型可从默认值推断，显式 `type` 优先。页面修改只对本次运行生效。两个示例各接收一个交易标的；基准列表随启动参数保存，供业绩对比使用。回测还会把生效设置写入结果目录的 `run-settings.json`。

在线启动由 WatchDog 执行。运行中的组不能切换参数。CTA 和 HFT 示例都需要在对应策略目录配置 `online.local.json`，默认只读。受管启停要求先登记组，运行身份不明时不要重复启动。

八 ETF 的回测与在线启动也使用策略清单。它固定八个交易标的，可以调整策略资金和每笔预留费用。在线入口使用 QMT 插件，首次部署先按[八 ETF 策略说明](../strategies/strategy_v1_wtpy/README.md)准备私有配置。观衡与 wtpy 分开安装时，可在观衡配置中的 `online_python` 指定 WatchDog 使用的解释器。

## 本地仿真券商

在新建业务网关时选择「Proxy 本地仿真撮合」，或在该实例的「交易路由与账本」切换。此路由使用本机的 `trade_paper.sqlite3` 管理资金、持仓和委托，从 QMT 获取行情、历史和证券资料。WT Trader 使用该实例的 `binding_id` 和客户端凭据。内置客户端默认为只读，需要本地仿真下单时，在「对外接入与证书」中单独授权策略客户端。

重新启动沿用 SQLite 中的现金、持仓、未完成委托和回报游标。初始化已有账本时须单独重置。先停止策略和 Proxy，在「交易路由与账本」核对参数并选择「归档并重置仿真账本」。管理器备份旧账本。重启 Proxy 后核实新账本代际与余额，重新确认策略启动。旧回报游标、未决命令和策略持仓状态不能跨账本沿用。

撮合范围为沪深主板 A 股和沪深 ETF 的人民币限价单。下单先用 QMT 核验证券、最小价位和交易日；配对内的沪深日历须覆盖运行日期。采用上海时间，只在连续竞价时段受理新单、以新到的对手盘口撮合。价格优先，同价按受理顺序，可部分成交。买单冻结限价本金及费用，卖单冻结可卖份额。默认 T+1，可在设置中指定适用 T+0 的 ETF。剩余当日委托收盘撤销，停机跨日由下次启动补做。行情断开期间保持挂单，恢复后从新报价继续。成交价格受可见盘口深度约束，不模拟交易所队列、集合竞价及涨跌停排队。持仓估值优先使用查询时可取得的行情快照，行情不可用时沿用最近成交估值。
