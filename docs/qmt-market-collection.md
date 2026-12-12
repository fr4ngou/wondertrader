# QMT 全推采集和盘后归档

部署保留现有业务 Proxy。采集用第二个 QMT 模型和第二个 Proxy 进程，两边各自使用配对目录、共享内存、监听端口和客户端凭据。观衡、在线策略和仿真撮合沿用业务地址。采集端口只提供全推与行情历史服务，采集客户端无需账户绑定或交易写入权限。

```text
QMT 业务模型 → 业务共享内存 → 业务 Proxy → 策略、仿真撮合、观衡
QMT 采集模型 → 采集共享内存 → 采集 Proxy → QuoteFactory → 盘中数据
                               采集 Proxy ← QueryBars ← 收盘核对 → 正式 DSB
```

## 盘中采集

采集模型向 QMT 订阅沪深全推，由采集配置确定允许进入归档的股票和 ETF。采集端独立维护行情队列、流游标和重放缓存。出现断线或溢出时，旧游标失效，接收方记录受到影响的时段。恢复后的实时快照只能说明当前行情。策略订阅同一标的时，继续从业务 Agent 接收自己的行情。

QuoteFactory 使用 C++ Parser 连接采集端口，接收有序增量后交给原生 Writer。行情事件只有一个盘中写入者。Writer 按交易时段生成 K 线，盘中更新 `.dmb`，收盘转入采集工作区。接收启动、行情连续性和收盘归档完成分别确认。

## 收盘核对

采集任务等待该交易日的 Writer 归档结束，再按交易时段核对每个标的的闭合 K 线。补数走采集 Proxy 的 `QueryBars`，沿用缓存优先、按权限下载及下载后回读。批量任务只在收盘后派发，串行控制来源负载。以后若需要在盘中批量补数，历史下载需要独立的 QMT 侧执行通道，避免长调用占住全推回调。

发布器按标的和周期读取原生归档，以行情标签合并数据。保留标签齐全、连续性检查通过的工作区数据。在分钟缺口、断流或队列溢出时，从 QMT 拉当天整个周期的数据，校验后替换当天的记录。生成新的标准 `.dsb` 后，先使用原生接口回读校验，再替换正式文件。上次归档及已完成的标的会保留，采集重启后继续补。停牌、未上市或 QMT 缺数据导致根数不足时，记录为待补，原文件保留。盘中 `.dmb` 由 WT Writer 管理，补数程序不写入盘中映射。

在线 WT 通过原生 Reader 读取归档。盘中急用缺失数据的策略可以显式调用 `get_bars()` 查当前闭合窗口；已经进入 `stra_get_bars()` 内存缓存的序列不随文件替换刷新。回测用原生 Reader 读取发布后的正式历史文件。

## Windows 部署

在装有 QMT 的 Windows x64 机器上准备原生插件和新版管理器。构建机的依赖见[部署说明](qmt-setup.md)。

```powershell
.\scripts\setup.cmd
.\scripts\build.cmd
.\scripts\start-qmt-proxy.cmd
```

1. 业务与采集共用同一个管理器程序目录。通过「+ 新建实例」向导创建 **全推数据采集网关**，为它指定独立的配对、模型名和监听端口。Windows 时区设为北京时间，`QuoteFactory` 按本机时间安排初始化和归档。
2. 在向导第二步检查合约表和 WtDtHelper 的路径。工程内安装时会自动填入初始化生成的 `build/contracts.json` 和 `build/wtpy/Lib/site-packages/wtpy/wrapper/x64/WtDtHelper.dll`。两项都可以改。自备合约资料选 WT 格式的沪深股票与 ETF 清单，形如 `{"SSE":{"510300":{"code":"510300","exchg":"SSE","product":"ETF"}},"SZSE":{}}`。原生插件目录选本次构建的 `build/qmt-adapters/runtime`。`WtDtHelper.dll` 取自 Windows x64 `wtpy` 的 `wtpy\wrapper\x64`。行情根目录留空时使用本实例的 `storage`。也可以给 `storage_root` 填写工程 `build` 下的独立绝对路径，管理器在其中建立 `work` 盘中工作区与 `history` 正式归档目录。**盘后 DSB 自动归档时间**默认 `16:00`，可设为 `15:30–23:59`，保存并准备时写入 `statemonitor.yaml` 的 `SD0930.proctime`。采集端口默认 `18444`，仅监听本机，须与业务端口不同。
3. 在对应 QMT「模型研究」中新建 `WT_QMT_COLLECTION`，或使用管理器填写的其他专用模型名。保存、编译并关闭编辑器后，在管理器 **「QMT Agent 与配对」** 标签页通过四步核验条并点击 **「安装 / 更新 QMT Agent」**，启动采集 Proxy 并在 QMT 运行专用模型，在 **「运行与拓扑」** 确认共享内存已握手连通。
4. 开盘前在 **「数据采集与归档」** 点击 **「启动 QuoteFactory」**。盘中可查看最近 `capture-status` 与 `<storage_root>\work\market\rt`；默认生成分钟线和日线，原始 Tick 文件归档关闭。保留 `QuoteFactory` 运行至设定的 `archive_time` 之后，系统自动将盘中数据核对并发布至 `<storage_root>\history`；可在同页「盘后 DSB 归档回执与核对」列表展开 `qmt-archive-YYYYMMDD.json` 查看失败标的明细，并点击 **「立即重试待补」** 或 **「全量重新核对」**。

### 归档结果与补跑

正式目录中的 `his/day`、`his/min1`、`his/min5` 是标准 WT 历史数据。`qmt-archive-YYYYMMDD.json` 记录当日已发布和待补的标的、周期、来源版本。每个标的、每个周期独立替换。进程中断后，待补任务在下一个允许补数的时段恢复。除了直接在 Web 界面「数据采集与归档」中执行补归档外，也可以从管理器目录手动执行一次命令行任务：

```powershell
<管理器使用的 Python> -B src/QmtAdapters/qmt_proxy.py collection publish --settings <storage_root>\collection.json --day YYYYMMDD
```

手工指定某天时使用已存在的采集工作区和 WT 归档标记。需要重新从 QMT 核对该日全量时，加 `--reconcile`。归档正式目录应由本发布器独占写入。Windows 上正在持有目标文件的原生读者可能导致替换延后，待补任务会重试。

在线的八 ETF、CTA/HFT 示例可直接使用「对外接入与证书」中生成的配置片段，或在本机 `online.local.json` 中手动填写 `market_data_root`（即 `<storage_root>\work\market`）及 `market_history_root`（即 `<storage_root>\history`）。使用原生 WT 的其他在线程序可以直接设置 `data.store.path` 及 `data.store.his_path`，后者指向正式目录的 `his`。已注册的 Python 历史加载器仍按 WT 的原生优先顺序工作。回测直接读取正式 DSB 时，在原生 wtpy 回测入口设置 `engine.configBTStorage('wtp', path=...)`，传入正式历史根目录。

## 验收范围

- 本机用 mock 验证两种配对的权限、订阅隔离、重连、队列满和批量补数重试。
- 在 Windows 验证真实共享内存和 QuoteFactory 落盘，使用八 ETF 和股票样本对照真实 QMT 行情。确认收盘补数后的文件能被原生 WT Reader 和回测读取。
- 开盘期间观察全推接收量、丢失区间和重连，记录满载时业务 RPC 的 P95、P99。采集侧验证使用只读凭据。

Windows 验收脚本在独立采集目录使用沪深各一只 ETF。使用管理器安装好的 Python 执行 `tests/integration/qmt_cpp_adapters/windows_collection.py`。`plugins` 运行原生插件 mock，要求构建适配器时加 `--regression-probes`。`storage --helper <WtDtHelper.dll 的完整路径>` 用模拟行情验证原生 DSB 写入与回读，只需指定 Windows x64 的 DLL，无需事先建立采集配对或登录 QMT。

真实链路从 `prepare --helper <WtDtHelper.dll 的完整路径>` 开始。该命令启动独立验收 Proxy，默认监听 `127.0.0.1:18445`。如端口已被占用，用 `--port <空闲端口>` 指定，后续 `install`、`status` 和 `history` 也使用同一个 `--port`。各端口的配对、工作区和验收归档保存在 `build/collection-validation/proxy-<端口>`。

在 QMT 里保存并编译专用的 `wtcollection` 模型后运行 `install`。运行该模型后，用 `status` 核验握手，再用 `history --day YYYYMMDD` 验证真实历史查询和 DSB 回读。正式采集归档由 QuoteFactory 的收盘标记触发。
