# QMT 全推采集和盘后归档

部署保留现有业务 Proxy。采集用第二个 QMT 模型和第二个 Proxy 进程，两边各自使用配对目录、共享内存、监听端口和客户端凭据。观衡、在线策略和仿真撮合沿用业务地址。采集端口只提供全推与行情历史服务，采集客户端无需账户绑定或交易写入权限。

```text
QMT 业务模型 → 业务共享内存 → 业务 Proxy → 策略、仿真撮合、观衡
QMT 采集模型 → 采集共享内存 → 采集 Proxy → QuoteFactory → 盘中数据
                               采集 Proxy ← QueryBars ← 收盘核对 → 正式 DSB
```

## 盘中采集

全推模型向 QMT 订阅沪深全市场行情。网关仅授权沪深股票和 ETF，合并下游订阅并分别分发。观衡服务管理器通过 `ListInstruments` 分页读取同一版本的证券目录，核对产品类型和上市、退市日期，再将当日采集范围保存到 `work/manifests/YYYYMMDD.json`。当日重启沿用这份清单。采集端独立维护行情队列、流游标和重放缓存。出现断线或溢出时，旧游标失效，接收方记录受到影响的时段。恢复后的实时快照只能说明当前行情。策略订阅同一标的时，继续从业务 Agent 接收自己的行情。

QuoteFactory 使用 C++ Parser 连接采集端口，接收有序增量后交给原生 Writer。行情事件只有一个盘中写入者。Writer 按交易时段生成 K 线，盘中更新 `.dmb`，收盘转入采集工作区。接收启动、行情连续性和收盘归档完成分别确认。

## 收盘核对

采集任务等待该交易日的 Writer 归档结束，再按交易时段核对每个标的的闭合 K 线。补数走采集 Proxy 的 `QueryBars`，沿用缓存优先、按权限下载及下载后回读。批量任务只在收盘后派发，串行控制来源负载。以后若需要在盘中批量补数，历史下载需要独立的 QMT 侧执行通道，避免长调用占住全推回调。

发布器按标的和周期读取原生归档，以行情标签合并数据。保留标签齐全、连续性检查通过的工作区数据。在分钟缺口、断流或队列溢出时，从 QMT 拉当天整个周期的数据，校验后替换当天的记录。生成新的标准 `.dsb` 后，先使用原生接口回读校验，再替换正式文件。上次归档及已完成的标的会保留，采集重启后继续补。未上市或已经退市的标的按证券资料排除。空响应不能证明停牌，数据不完整时记录为待补并保留原文件。盘中 `.dmb` 由 WT Writer 管理，补数程序不写入盘中映射。

在线 WT 通过原生 Reader 读取归档。盘中急用缺失数据的策略可以显式调用 `get_bars()` 查当前闭合窗口；已经进入 `stra_get_bars()` 内存缓存的序列不随文件替换刷新。回测用原生 Reader 读取发布后的正式历史文件。

## Windows 部署

QMT 前置机只运行 QMT Proxy 管理器、网关和券商终端。观衡宿主运行观衡服务管理器、QuoteFactory 与 WT。两端可同机。首次部署与证书签发见[部署说明](qmt-setup.md#登记上游网关)。

1. 在 QMT Proxy 管理器的「+ 新建实例」中选择「全推行情网关」，指定独立模型名和端口，例如 `WT_QMT_COLLECTION` 和 `18444`。默认仅监听本机。分机时在「对外接入与证书」设置可从观衡宿主访问的端点。
2. 在 QMT「模型研究」新建同名 Python 模型，保存、编译并关闭编辑器。到「QMT Agent 与配对」安装模型，启动 Proxy，在 QMT 中运行模型，再核对握手。
3. 在观衡宿主运行 `.\scripts\start-guanheng-manager.cmd`，在「上游网关连接」登记独立的全推只读凭据。确认全推 Proxy 和 Agent 就绪。盘后需要下载终端缺失的历史时，签发证书时勾选历史下载权限。
4. 在观衡宿主准备下列 JSON，将路径改成本机实际路径。运行 `.\scripts\build.cmd adapters` 可构建同一版本的原生插件和 QuoteFactory。按上海时间运行，`archive_time` 默认 `16:00`，可设为 `15:30–23:59`。

```json
{
  "binaries": "D:/wondertrader/build/qmt-adapters/runtime",
  "data_helper": "D:/wondertrader/build/wtpy/Lib/site-packages/wtpy/wrapper/x64/WtDtHelper.dll",
  "archive_time": "16:00",
  "archive_tick": false
}
```

5. 在「行情采集」勾选「托管 QuoteFactory」，填写行情存储根目录和统一交易日历，将「原生 Writer 部署配置」指向上面的 JSON。回执目录可留空，默认使用行情根目录下的 `history`。发布配置后，开盘前点击「启动采集」。盘中核对 `work/quote-factory/capture-status` 和 `work/market/rt`。默认只归档 K 线，不能据此认定具备全市场 Tick 回测数据。

默认自动获取上游沪深股票和 ETF。若只采集白名单，在原生 Writer 部署配置里加入 `"contracts": "D:/wondertrader/build/contracts.json"`。文件按 WT 格式保存，例如 `{"SSE":{"510300":{"product":"ETF"}},"SZSE":{}}`。实际范围取白名单与当日可用目录的交集。新增证券在下一次生成日清单时纳入，使用白名单时也须更新该文件。新网关无需随证券变化重新配对或安装 Agent。

### 统一交易日历

观衡宿主构建时，如 `build/calendar.json` 不存在，使用工程随附的休市表初始化。部署人员须在覆盖到期前依据沪深交易所公告复核新版本。输入 JSON 包含 `calendar_coverage` 和 `calendar_weekday_closures`，各自包含 `SH`、`SZ`。前者为首末日期，后者为按升序列出的工作日休市日期，均使用整数 `YYYYMMDD`。沪深采集要求休市表一致。

在工程根目录生成候选版本。将示例路径与来源说明换成已核实的材料。

```powershell
py -3.12 -B scripts/qmt_calendar.py --input D:/calendar/reviewed.json --source "沪深交易所公告及本地复核记录编号" --output build/calendar-next.json
```

脚本打印根据覆盖范围和工作日休市表计算的版本号。脚本检查格式和日期，公告真实性及休市表完整性仍需人工核实。

1. 在当日归档完成后、下一交易日清单生成前，停用相关服务并备份现行版本。网关首次切换到外部版本时要确认已更新 Agent 模型。
2. 在前置机将同一份已审核日历发布到业务和全推配对各自的 `.manager/calendar.json`。在观衡宿主将「统一交易日历」指向本机同一版本，发布配置。只传递日历文件，两台机器无需互访配对目录。
3. 重启各 Proxy，核对 `GetRuntimeInfo` 返回的 `calendar_version` 和覆盖区间。再启动采集及相关服务。日历不一致或未覆盖目标日期时，先修复日历。需要回滚时在相同维护窗口恢复两端备份并重新核验。已固化的历史清单保留原版本。

### 旧版采集交接

1. 升级前停用旧采集及其自启任务，核实工作区的 `collection.lock` 已释放，同时确认原生 Writer 进程已经退出。仅移除实例登记无法证明已退出。
2. 备份并迁移原有 `work`、`history`、每日清单和 `qmt-archive-*.json` 回执到观衡宿主的行情根目录。核对最后已归档交易日、工作区和回执，保留旧数据以便检查。
3. 新版 QMT Proxy 管理器将旧库的 `collection_configs` 封存为 `legacy_collection_configs`，不再从中启动采集。旧版固定范围配对需要新建动态全推配对并安装对应模型。完成只读证书激活后，仅在观衡宿主启用采集并核对接续写盘情况。

### 归档结果与补跑

正式目录中的 `history/his/day`、`history/his/min1`、`history/his/min5` 是标准 WT 历史数据。`history/qmt-archive-YYYYMMDD.json` 记录当日清单版本、已发布及待补的标的、周期和来源版本。每个标的、每个周期独立替换。进程中断后，待补任务在下一个允许补数的时段恢复。Windows 上原生读者持有目标文件时，替换可能延后。

在观衡服务管理器「行情采集」启动采集服务，点击「刷新回执」，输入交易日 `YYYYMMDD` 并点击「补数重试」。提交只表示登记请求，完成情况以回执为准。补跑依赖当日固化清单和 Writer 归档标记。旧数据若缺少对应历史清单，不能用今天的标的列表代替。

策略共享配置由观衡服务管理器发布到 `market_data.json`。行情根目录下 `work/market` 用于盘中数据，`history` 用于正式历史。策略按自身 `market_data.mode` 选用数据源。原生 Reader 的 `data.store.path` 对应盘中目录，`data.store.his_path` 对应 `history/his`。回测以 `engine.configBTStorage('wtp', path=...)` 读取正式历史根目录。

## 验收范围

- 本机用 mock 验证两种配对的权限、订阅隔离、重连、队列满和批量补数重试。
- 在 Windows 验证真实共享内存和 QuoteFactory 落盘，使用八 ETF 和股票样本对照真实 QMT 行情。确认收盘补数后的文件能被原生 WT Reader 和回测读取。
- 开盘期间观察全推接收量、丢失区间和重连，记录满载时业务 RPC 的 P95、P99。采集侧验证使用只读凭据。

Windows 验收脚本在独立采集目录使用沪深各一只 ETF。使用管理器安装好的 Python 执行 `tests/integration/qmt_cpp_adapters/windows_collection.py`。`plugins` 运行原生插件 mock，要求构建适配器时加 `--regression-probes`。`storage --helper <WtDtHelper.dll 的完整路径>` 用模拟行情验证原生 DSB 写入与回读，只需指定 Windows x64 的 DLL，无需事先建立采集配对或登录 QMT。

真实链路从 `prepare` 开始。该命令启动独立验收 Proxy，默认监听 `127.0.0.1:18445`。如端口已被占用，用 `--port <空闲端口>` 指定，后续 `install`、`status` 和 `history` 也使用同一个 `--port`。各端口的配对和验收归档保存在 `build/collection-validation/proxy-<端口>`。

在 QMT 里保存并编译专用的 `wtcollection` 模型后运行 `install`。运行该模型后，用 `status` 核验握手，再用 `history --day YYYYMMDD --helper <WtDtHelper.dll 的完整路径>` 验证真实历史查询和 DSB 回读。正式采集归档由 QuoteFactory 的收盘标记触发。
