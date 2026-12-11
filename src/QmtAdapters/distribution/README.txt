QMT Proxy Manager · Windows x64 离线部署包

1. 在 QMT 所在的 Windows 电脑解压整个 ZIP，使用独立版本目录。
2. 准备 CPython 3.12 x64，安装组件选 Tcl/Tk、venv 和 pip。
   这套 Python 用于管理器和 Proxy；采集终端 SDK 使用 QMT 配套的 Python 3.6.8。
   若有多个 Python，可在 PowerShell 设置
   $env:QMT_MANAGER_PYTHON = '<3.12 x64 python.exe 的绝对路径>'
3. 在解压目录运行 .\Start-QmtManager.cmd --check。它离线安装包中固定的 Windows wheel，
   在程序目录的 runtimes 下建立可复用环境，
   验证 Tk、Proxy/Agent 生成器与 gRPC 接口。检查不接触真实 QMT。
4. 首次打开 Start-QmtManager.cmd 进入初始化向导。填写模型与安装路径、账户与能力、网络设置，
   或导入配置后核对差异。唯一有效的旧登记自动沿用；其他目录的已有配对可在向导中选择。
   保存配对后进入「QMT Agent」设置，先在 QMT 创建同名模型、保存并编译，再安装 Agent。在运行状态页查看握手。以后启动直接显示运行状态。点右上角「设置 → 常规」可导入、导出部署参数，导出文件省略资金账号和密钥。
5. 先在 QMT「模型研究」创建与管理器配置同名的 Python 模型，保存并确认编译成功，关闭编辑器。
   再到「设置 → QMT Agent」页点击「安装 / 更新 QMT Agent」。更新已有模型前先停止运行并关闭编辑器。安装后，
   新配对交易模式默认只读。在「账户与能力」填好资金账号即可预选交易写入，保存并确认后对新配对生效。支持交易的配对可在「设置 → 账户与能力 → 交易写入」切换为读写，所有已绑定该账户的客户端共用此设置。
   在 QMT 手工启动模型。用同一配对启动 Proxy，核对 Agent 握手与所需业务状态。
   退出时点窗口右上角 ×，点「确定」等待当前实例停止后退出；点「取消」返回管理器。最小化窗口可保留后台服务。
6. 工程内可在同一个 build 目录重复运行 qmt-proxy --no-zip，更新发行文件并保留原配对和配置。
   复制发行包只分发公开程序材料；目标机器上的私钥、生成脚本与真实配置单独管理。
7. 「设置 → 全推采集」用于单独的只读采集端口、配对和 QMT 模型。需要用 adapters --collection 构建的
   qmt-adapters/runtime、原版 Windows x64 wtpy 的 WtDtHelper.dll 和当前沪深合约清单。
   收盘后采集控制台用独立配对补数，正式历史目录可交给原生 WT Reader 读取。
