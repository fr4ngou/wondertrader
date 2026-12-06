# 构建与产物清理手册

类型：操作手册。覆盖仓库文档检查、原生 C++ 构建入口及临时测试/构建产物的清理规范。

## 常用构建与检查命令

```powershell
# 1. 文档路由与结构完整性检查（Python 3.10+ 标准库）
python -B scripts/project.py start
python -B scripts/project.py check

# 2. 原生核心检查与完整构建（Windows x64 MSVC + CMake + Ninja）
python -B scripts/native.py doctor
python -B scripts/native.py all --jobs 4
```

- 日常本地 CI（文档 + 软件回归 + 执行链 E2E）见 [本地 CI 手册](local-ci.md)。
- 外部临时构建根目录通过环境变量 `WT_BUILD_ROOT` 指定；依赖定义清单见 [native-dependencies.json](../../config/native-dependencies.json)。

## 构建安装验证与测试产物清理

每次构建、安装验证和测试的执行者必须在任务结束时清理自己生成的临时目录，包括 `--work`、CI `--output`、`build/pytest-*`、执行临时目录、解压测试包及临时虚拟环境。

1. **先核后删**：确认目标路径属于本次任务创建的临时叶目录，核实无在运行进程占用且未包含独有未转存证据或目录联接目标。
2. **转存必要收据**：先把后续追溯必需的源码摘要、`RESULT.json`、失败日志和回归报告转存到任务交付记录，再清理大体积构建缓存与中间文件。
3. **验证清理结果**：使用 `Remove-Item -LiteralPath <已核实临时目录> -Recurse`，清理后核对目标目录已消失，并与 [工作树收尾](../development/workflow.md#worktree收尾) 同步完成交接。

## Windows QMT Proxy 管理器

在 Git 工作树根目录用 Python 3.10+ 和 pip 执行构建。构建机可以运行 Windows、macOS 或 Linux。默认下载 CPython 3.12 Windows x64 的固定 wheel，并与包内锁文件核对 SHA-256。

```powershell
python -B scripts/project.py build qmt-proxy-manager
# 自定义输出目录，或使用已备齐的离线 Windows wheels
python -B scripts/project.py build qmt-proxy-manager --output '<发布目录>' --wheelhouse '<wheel 目录>'
```

默认产物为 `build/qmt-proxy-manager/QmtProxyManager-win-x64.zip`。解压后包括 Windows 管理器、Proxy、Agent 生成器源码、共享内存组件、Protobuf 协议、SDK 采集工具、CPython 3.6.8 许可证、离线 wheels 和文件摘要清单。目标 Windows 须安装带 Tcl/Tk、venv 和 pip 的 CPython 3.12 x64，QMT 终端和它的 3.6.8 SDK 由部署机提供。包内 `README.txt` 给出启动和升级步骤。

目标机解压后，先运行 `.\Start-QmtManager.cmd --check` 进行离线安装、校验原生依赖和生成一次临时 SDK，再双击 `Start-QmtManager.cmd`。当多个 Python 共存时，将 `QMT_MANAGER_PYTHON` 指向所选的 `python.exe`。运行环境归当前登录用户，升级在独立版本目录解压；账户、配对和生成的 Agent 存放在单独的私有目录中。[QMT Proxy 部署](qmt-proxy-wtpy.md)

## 观衡与 wtpy 的独立 Windows 发行包

新机安装 Git、Python、Node.js 和 MSVC，克隆工程与 wtpy，然后编译、组包及检查产物的完整命令见[全新 Windows x64 打包观衡与 wtpy](windows-packaging.md)。默认运行包为 `build/dist/Guanheng-win-x64.zip`。

已有 C++ 依赖环境的构建机也可用 `build qmt-adapters --dependency-prefix <已有依赖目录>`。跨机器组包时，将三个组件 ZIP 按原结构放在同一构建根目录，在相同源码版本上执行 `package guanheng`。

首次应用构建从包源准备依赖。离线构建可用 `--wheelhouse` 指定 wtpy 的 wheels（含 Flit 3.12.0 和模板中固定的 Windows CPython 3.12 依赖），用 `--backend`、`--observer-wheels`、`--node`、`--npm-cli`、`--npm-cache` 指定观衡原构建器的离线输入。运行包自带前端静态文件、应用 wheels、wtpy、启动脚本和示例配置。

### 解压到工程以外运行

在运行机准备 CPython 3.12 x64、uv 和对应的 Microsoft VC++ x64 运行库。将 ZIP 解压到新的版本目录，在该目录运行如下命令。如果默认 Python 是其他版本，先将 `GUANHENG_PYTHON` 设为 3.12 的 python.exe 完整路径。安装后的虚拟环境绑定本次解压路径。

```powershell
.\Install.cmd --config D:\GuanhengData\settings.json
.\Observer.cmd
```

首次安装会在指定位置生成配置。以后版本可指向同一个配置文件。默认浏览器地址为 `http://127.0.0.1:18143`。配置中的相对路径按 settings.json 所在目录解析。

- **八 ETF 回测**　在配置里填写 `frozen_archive`（含 input.json 和 WT 基础文件的输入目录）、`history_loader`（可用的 QMT 历史 loader.json），真实终端历史可设 `history_origin` 为 `qmt_terminal`。运行 `.\Backtest.cmd`，每次单独生成结果并发布到 `archive_root`。观衡 Web 读取同一个归档目录。
- **实盘通道只读观察**　在配置里填写当前只读 `pair` 目录。可用 `client_config` 指定单独签发的客户端配置。`quote_code` 指定行情代码，留空只观察交易通道。运行 `.\Observe-Live.cmd --observe-seconds 30`，通过终端的 `WT on_channel_ready` 和本次运行目录中的 WT 日志查看通道状态。
- **版本升级**　解压到另一个版本目录，运行 Install.cmd 并指定原 settings.json。配对、私钥、生产配置、行情输入、归档及运行日志由部署机保存。
