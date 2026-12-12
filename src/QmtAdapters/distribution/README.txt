QMT Proxy 管理器 · Windows x64

1. 在 QMT 所在的 Windows 电脑上解压 ZIP，或进入 qmt-proxy --no-zip 生成的运行目录。
   准备含 venv 和 pip 的 CPython 3.12 x64。若系统默认使用其他版本，在 PowerShell 设置
   $env:QMT_MANAGER_PYTHON = '<3.12 x64 python.exe 的绝对路径>'
2. 执行 .\Start-QmtManager.cmd --check。启动器用包内 wheel 在程序目录的 runtimes 下
   建立运行环境，验证管理服务、系统托盘、Proxy、Agent 生成器和 gRPC。此步无需登录 QMT。
   检查通过后，执行 .\Start-QmtManager.cmd 打开本机 Web 管理器。
3. 用「+ 新建实例」配置业务网关或全推采集网关。各实例使用独立的配对、QMT 模型和端口。
   启动前检查业务实例的「交易路由与账本」。本地仿真使用独立账本，内置客户端默认为只读。
   需交易的客户端在「对外接入与证书」单独授权。采集实例不使用交易权限。
4. 登录 QMT 后，在「模型研究」创建同名 Python 模型，保存、编译并关闭编辑器。
   在管理器对应实例的「QMT Agent 与配对」点击「安装 / 更新 QMT Agent」。更新时先停止该模型。
   启动 Proxy，在 QMT 中用终端内置 Python 运行同名模型，在「运行与拓扑」核对握手。
5. 采集实例的「数据采集与归档」使用 adapters --collection 构建的 qmt-adapters/runtime、
   Windows x64 wtpy 的 WtDtHelper.dll 和 WT 格式合约清单。配置历史行情根目录后，可在该页
   启动 QuoteFactory。收盘后，从归档回执检查发布和待补结果。正式历史目录可交给 WT Reader。
6. 在同一个工程 build 目录重新运行 qmt-proxy --no-zip，可更新程序和公开模板，保留配对和本机配置。
   发行 ZIP 仅分发公开程序材料。目标机器上的账户配置、私钥和已生成的模型另行保存。
