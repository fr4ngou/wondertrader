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

将客户端的 `client.csr` 交给 Proxy 管理员。在 Proxy 机上核实请求所属的客户端后签发，并把证书与实例 ID、权限一同登记。示例仅授予行情和历史读取。需要补历史时，可在源配对具备该能力的条件下加 `--download`。授权访问账户时指定 `--binding <当前配对的 binding_id>`。该客户端可以查询此账户并订阅回报。支持交易的配对一旦开启全局「交易写入」，所有绑定该账户的 SDK 客户端也可以请求下单和撤单。升级旧版前请核对已登记的绑定，旧证书上的逐客户端写入位已由全局开关接管。行情研究机只需要行情时，签发时留空账户绑定。私钥和账户绑定均留在生成材料的那台机器。配对目录内 `ca.key` 属于签发方，读权限与服务器私钥同级。

```powershell
& python .\src\QmtAdapters\qmt_proxy.py client-issue --pair '<私有配对目录>' --csr '<收到的client.csr>' --out '<颁发证书.pem>'
```

管理员将签发的公有证书和该配对的 `ca.pem` 交还申请实例，客户端通过可信渠道核对 CA 指纹。客户端用自己的私钥验证证书匹配，生成 `client.json`。后续回测 C++ Loader、WT 行情插件和独立 Python SDK 使用这里的连接配置。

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

`Client` 提供六组生成的 gRPC 存根，`market`、`history`、`reference`、`accounts`、`orders`、`reports`。常用行情流程通过以下封装管理订阅意图。每份订阅选一名应用消费者，处理完整批次后返回。保存游标与业务结果有跨进程事务要求时，消费方需要具备幂等性。给普通 RPC 指定 timeout，查询分页沿用 next_page_token。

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

`replace(key, securities)` 原子替换这一份订阅的证券集合。`unsubscribe(key)` 关闭单份逻辑订阅。`unsubscribe_all()` 持久登记本实例的全部关闭意图，再逐份执行 CloseSubscription，其他证书下的实例继续接收行情。在显式关闭回复丢失后，再执行 `unsubscribe_all()`，或对尚存的句柄执行 `watch()`，会继续关闭。`close()` 关闭本进程连接并保留意图。

网络短时中断时，`watch()` 用原修订和最后已处理游标续读。游标失效先通知 `cursor_expired`，再请求新快照。服务端明确返回原订阅已回收时，先通知 `subscription_expired`，再分配新的远端订阅 UUID；业务侧使用的本地句柄继续有效。处理函数抛出异常的批次不会推进游标。每份客户端的 SQLite 文件按配对 CA 和客户端 UUID 隔离。

## WT 原生插件的连接和账户恢复

`proxy.timeout_ms` 指定建连及普通 RPC 的时间预算。`WatchTicks` 和 `WatchTradeReports` 使用独立的无进展超时 `proxy.stream_idle_timeout_ms`。每收到一帧行情、交易回报或心跳都会重新计时。该值默认取 `timeout_ms` 与 15000 毫秒中的较大者，可容纳 Proxy 默认的 5 秒心跳。调整服务端心跳时，将客户端无进展超时设为大于心跳间隔并留出网络延迟。连续收帧的订阅可跨过多个普通 RPC 期限，静默超时后客户端从保存的游标重连。

Trader 登录及重连后用原游标追赶交易回报。四项账户查询已交付、未决命令已核验，且收到本次流的首个追平心跳后，具备交易权限的实例才可发出新指令。查询先看到尚未归属的挂单而回报后来确认本机委托号时，Trader 以已核实的归属重建账户基线，恢复 WT 的本地委托号与未成交量。进入新交易日也会重新读取资金、持仓、委托、成交；这些基线替换此前的 WT 投影。历史回报重放和账户重建均不会重发原委托。

现金账户按 QMT 当前持有量与可卖量向 WT 提供总仓及可用仓。WT 的昨仓槽承载这两个汇总值，今仓槽在快照中置零。协议的 `yesterday_quantity` 保留 QMT 昨夜拥股的含义，盘中卖出后可以超过当前持有量。需要精确区分昨仓和今仓的策略应使用额外的持仓来源。
