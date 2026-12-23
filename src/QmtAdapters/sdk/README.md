# 多客户端连接及订阅恢复

每个 WT 或独立 Python 系统拥有自己的私有实例目录、客户端证书和 UUIDv4。Proxy 根据 mTLS 证书指纹确认实例，再核实订阅句柄中的 client_id。两个实例订阅相同证券时各有独立逻辑订阅，Proxy 按证券并集向 Agent 订阅。本机配对默认监听回环地址。以下操作用于新增可通过网络访问的实例。

## 颁发客户端证书

在 Proxy 机首次执行配对命令时，追加两项参数。用该机实际监听 IP 和客户端能够解析的内网 DNS 或 IP 替换示例。客户端连接此名称时会验证服务端证书的 SAN。

```powershell
# 添加到已有 qmt_proxy.py pair 命令末尾
--listen-host <Proxy内网IP> --server-name <Proxy内网DNS或IP>
```

以下命令在相应机器的仓库根目录执行，Python 环境使用部署手册中的 Proxy 依赖。在每台客户端机上运行一次身份初始化。它生成私钥、client.id 和公开的签名请求。再次执行会校验并复用同一身份。Windows 使用私有 ACL 目录。请把新目录建在已存在的父目录下。

```powershell
$tool = '.\src\QmtAdapters\qmt_proxy.py'
$client = '<本实例的私有目录>'
& python $tool client-init --directory $client
```

将客户端的 `client.csr` 交给 Proxy 管理员。日常推荐在 QMT Proxy 管理器的「对外接入与证书」中粘贴 CSR 签发，也可在 Proxy 机命令行签发并登记实例 ID 与权限。示例授予行情查询，历史 K 线查询自动由 QMT 下载并读取。授权访问账户时指定 `--binding <当前配对的 binding_id>`，该客户端可以查询此账户并订阅回报。新签发证书默认只读（`writes_enabled=false`）；需要下单或撤单的策略客户端须在 QMT Proxy 管理器中显式授予该证书的交易写入权限。观衡、采集与行情研究客户端只需只读权限，纯行情客户端签发时留空账户绑定。私钥和账户绑定均留在生成材料的那台机器。配对目录内 `ca.key` 属于签发方，读权限与服务器私钥同级。

```powershell
& python .\src\QmtAdapters\qmt_proxy.py client-issue --pair '<私有配对目录>' --csr '<收到的client.csr>' --out '<颁发证书.pem>'
```

管理员将签发的公有证书和该配对的 `ca.pem` 交还申请实例，客户端通过可信渠道核对 CA 指纹。客户端用自己的私钥验证证书匹配，生成 `client.json`。Python 历史加载器、WT 行情和交易插件、独立 Python 客户端都使用这套连接配置。

```powershell
& python $tool client-activate --directory $client --cert '<收到的证书.pem>' --ca '<收到的ca.pem>' --host '<服务端证书中的名称>' --port 18443
```

其他 WT 按同一流程独立登记。签发后的登记立即对新 RPC 生效。同一 CSR 和权限可重新导出原证书。修改已有 WT 的账户绑定或历史补数授权，也使用证书轮换。先停止旧客户端，在新私有目录运行 `client-init --reuse-id <原UUID>`，管理员核准新公钥后执行 `client-issue --rotate`，再对新目录执行 `client-activate`。轮换成功即停用旧证书。把 WT 指向新目录的 `client.json` 再启动；原目录已有不同证书时，`client-activate` 会拒绝覆盖。需要继续订阅时，在旧客户端关闭后用 SQLite backup 迁移原订阅状态，再以相同 UUID 重连。同一配对内做上述调整可沿用正在运行的 QMT Agent。

## 独立 Python 程序

安装 `src/QmtAdapters/proxy/requirements.txt` 的依赖，生成与服务端同版的 Python 存根，再设置模块路径。在本仓库中执行入口时会加载已有的 Windows 私有目录模块。工程外独立打包时，请同时携带或安装 connectors/qmt_shm/agent 与 host 对应的模块和运行依赖。

```powershell
$repo = (Get-Location).Path
& python -m pip install -r "$repo\src\QmtAdapters\proxy\requirements.txt"
& python "$repo\src\QmtAdapters\proxy\generate.py" --output "$client\sdk"
$env:PYTHONPATH = "$repo\src\QmtAdapters;$client\sdk"
```

`Client` 提供六组生成的 gRPC 存根，`market`、`history`、`reference`、`accounts`、`orders`、`reports`。常用行情流程通过以下封装管理订阅意图。每份订阅选一名应用消费者，处理完整批次后返回。保存游标与业务结果有跨进程事务要求时，消费方需要具备幂等性。给普通 RPC 指定 timeout，仅分页接口使用 next_page_token。

```python
from threading import Event
from sdk.python_client import Client

client = Client(r"<私有实例目录>\client.json")
stop = Event()
try:
    # 此示例的实例只维护一份订阅。重启后复用已经写入意图库的本地标识。
    owned = client.intents()
    key = owned[0] if owned else client.subscribe(["510300.SH", "159915.SZ"])

    def consume(batch):
        for tick in batch.ticks:
            print(tick.instrument.stock_code, tick.time_ms)

    client.watch(key, consume, lambda reason: print("需要新快照", reason), stop)
finally:
    client.close()
```

动态全推客户端可用 `client.subscribe(markets=["SH", "SZ"])` 订阅沪深股票及 ETF，用 `client.replace(key, markets=["SH"])` 改为只收沪市。每次 `SetSubscription` 仅填写 `markets` 或 `instruments` 之一。两种方式共用 `WatchTicks` 和 `CloseSubscription`。全推流以空快照起步，随后发送增量。

`replace(key, securities)` 原子替换这一份订阅的证券集合。`unsubscribe(key)` 关闭单份逻辑订阅。`unsubscribe_all()` 持久登记本实例的全部关闭意图，再逐份执行 CloseSubscription，其他证书下的实例继续接收行情。在显式关闭回复丢失后，再执行 `unsubscribe_all()`，或对尚存的句柄执行 `watch()`，会继续关闭。`close()` 关闭本进程连接并保留意图。

网络短时中断时，`watch()` 用原修订和最后已处理游标续读。游标失效先通知 `cursor_expired`，再请求新快照。服务端明确返回原订阅已回收时，先通知 `subscription_expired`，再分配新的远端订阅 UUID；业务侧使用的本地句柄继续有效。处理函数抛出异常的批次不会推进游标。每份客户端的 SQLite 文件按配对 CA 和客户端 UUID 隔离。

### 批量查询历史 K 线

`proxy/generate.py` 将共用历史客户端随协议桩发布到 `qmt.proxy.v1.bars_client`。独立部署观衡时请更新 SDK。历史查询失败时可读取尾部字段 `x-qmt-error-code`。只有 `CALENDAR_RANGE` 表示日历末端缺失，观衡在查询包含今天时可重试到昨天。`CALENDAR_START` 表示起始日期过早，`BAR_PROTOCOL` 表示协议不匹配，`BAR_CLOCK_SKEW` 表示 Agent 无法安全使用 Proxy 的截止时间。Agent 仅容忍同一分钟内最多 2 秒的超前偏差，返回记录仍须在两端均已闭合。

通过 `history.bars.HistorySource(client)` 的 `query` 和 `query_batch` 传入 WT 标准证券代码和带时区的起止时间。业务 Proxy 和全推 Proxy 统一使用 `QueryBars` 和 `QueryBarsBatch`。Agent 同步下载并读取 K 线，过滤分钟线的北京时间 09:30 标签，直接编码 Protobuf。每个请求一次返回，单查读 `bars`，批查按请求证券顺序读 `results`。允许部分记录和空结果。K 线没有分页令牌和来源版本。调用方按需核对停牌和覆盖范围。

单次最多 16 只证券，共用周期、时间窗口与复权口径。1 分钟、5 分钟和日线每批分别最多跨 90、366 和 731 个上海自然日。每批按交易日估算最多 10,000 根，单个交易日按 240、48、1 根估算。SDK 按证券和日期拆分，共用总超时。只有明确的 `BAR_LIMIT` 会触发进一步拆分。队列满或工作线程满应稍后重试。全推端全天可查获授权证券的原价，业务端支持原有复权选项。

直接使用生成桩时，单查的 `instrument` 和批查的 `instruments` 都与 `range`、`period`、`adjustment`、`as_of_ms` 同级。必须发送请求 metadata `x-qmt-bars-wire: bars-protobuf-v2`。在成功和 `BAR_LIMIT` 响应中核对同名尾部字段，并读取 `x-qmt-as-of-ms`。实时查询首次传 0，后续请求沿用首段返回的截止时间。缺少标识或截止时间不一致时整次失败。建议直接用上述封装完成分段和检查。

`HistoryService.QueryDailySuspensions` 查询一只证券的日线停牌标记。请求用北京时间 `YYYYMMDD` 指定起止范围（含首尾，最多 731 个自然日）。Agent 用 `fill_data=True` 取得停牌标记，Proxy 只返回实际日期和布尔值 `suspended`。需要判断日期是否为交易日时，调用方可使用 `GetTradingDays`。Python 用 `HistorySource(client).query_daily_suspensions(code, first_day, last_day)` 返回按实际日期索引的状态。

更新 Proxy、SDK 协议桩与采集端。用管理器原地刷新配对，安装新版 Agent 后再启动查询。

Agent 在共享内存认证帧中携带响应类型和原始 Protobuf 字节。Proxy 核验帧后直接返回。SDK 校验证券集合和顺序、时间边界以及跨段重复。

两种查询的 `Bar.time` 都是 Unix 秒，沿用 QMT 的原始时间标签。分钟线按结束时间标记，日线沿用来源的上海日期标签。查询窗口为 Unix 毫秒半开区间，窗口按来源标签筛选。例如查询至 15:00 且需要包含结束于 15:00 的分钟线，右界要晚于 15:00。交易日从 `time` 按北京时间推导。

沪深股票和 ETF 分钟线的开盘占位记录由 Agent 统一过滤。更新时需同步刷新配对中的 `strategy.py` 和生成桩。旧分页协议无法混用，详见[性能优化方案](../../../docs/specs/qmt-performance-optimization.md)。

## WT 原生插件的连接和账户恢复

`proxy.timeout_ms` 指定建连及普通 RPC 的时间预算。`WatchTicks` 和 `WatchTradeReports` 使用独立的无进展超时 `proxy.stream_idle_timeout_ms`。每收到一帧行情、交易回报或心跳都会重新计时。该值默认取 `timeout_ms` 与 15000 毫秒中的较大者，可容纳 Proxy 默认的 5 秒心跳。调整服务端心跳时，将客户端无进展超时设为大于心跳间隔并留出网络延迟。连续收帧的订阅可跨过多个普通 RPC 期限，静默超时后客户端从保存的游标重连。

Trader 登录及重连后用原游标追赶交易回报。四项账户查询已交付、未决命令已核验，且收到本次流的首个追平心跳后，具备交易权限的实例才可发出新指令。若回报后来确认一笔已经发布的挂单属于本机，或遇到跨交易日、回报断档，Trader 使通道退出就绪状态并停止写入。由新的 WT 进程重新读取资金、持仓、委托和成交。恢复时用原命令身份核查委托结果。

现金账户按 QMT 当前持有量与可卖量向 WT 提供总仓及可用仓。WT 的昨仓槽承载这两个汇总值，今仓槽在快照中置零。协议的 `yesterday_quantity` 保留 QMT 昨夜拥股的含义，盘中卖出后可以超过当前持有量。需要精确区分昨仓和今仓的策略应使用额外的持仓来源。
