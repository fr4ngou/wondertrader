QMT Proxy Manager · Windows x64 离线部署包

1. 在 QMT 所在的 Windows 电脑解压整个 ZIP，使用独立版本目录。
2. 准备 CPython 3.12 x64，安装组件选 Tcl/Tk、venv 和 pip。
   这套 Python 用于管理器和 Proxy；采集终端 SDK 使用 QMT 配套的 Python 3.6.8。
   若有多个 Python，可在 PowerShell 设置
   $env:QMT_MANAGER_PYTHON = '<3.12 x64 python.exe 的绝对路径>'
3. 在解压目录运行 .\Start-QmtManager.cmd --check。它离线安装包中固定的 Windows wheel，
   在当前登录用户的 %LOCALAPPDATA%\QmtProxyManager\runtimes 建立可复用环境，
   验证 Tk、Proxy/Agent 生成器与 gRPC 接口。检查不接触真实 QMT。
4. 双击 Start-QmtManager.cmd 打开管理器。在向导中选择目标 QMT 安装目录、
   私有配对目录与公开配置示例。内置 SDK 信息须从本机 QMT 采集，
   对应的官方许可证原件已在 src\QmtAdapters\distribution\CPYTHON-3.6.8-LICENSE.txt。
5. 在 QMT「模型研究」先创建专用 Python 模型并关闭编辑器；管理器安装匹配的 Agent 后，
   在 QMT 手工启动模型。用同一配对启动 Proxy，核对 Agent 握手与所需业务状态。
6. 升级时将新发行包解压到另一目录。保留原来的配对、账户状态和客户端身份。
   复制发行包只分发公开程序材料；目标机器上的私钥、生成脚本与真实配置单独管理。
