# QMT 离线接口回归

从仓库根目录使用 Python 3.10+ 和已安装 Proxy 依赖的虚拟环境。首次准备环境时执行第一条，日常修改后执行第二条。

```shell
python -m pip install -r src/QmtAdapters/proxy/requirements.txt
python -B -m unittest discover -s tests/integration/qmt_cpp_adapters -v
```

只运行本目录的新场景可执行：

```shell
python -B -m unittest discover -s tests/integration/qmt_cpp_adapters/mock_qmt -v
```

测试在回环地址的随机端口运行正式 Proxy 的 `serve` 入口。每例生成临时证书、客户端身份、合成账户和 SQLite 库。客户端通过真实 mTLS/gRPC 请求 Proxy，终端线程执行仓库的 Agent 入口、行情转换、交易内核和回报回调。模拟终端提供 `ContextInfo`、`passorder`、`cancel` 等入口。Proxy 与 Agent 间的请求及回复在内存中序列化交付，可以直接在 Mac 上运行。

| 接口组 | 本目录的验收场景 |
|---|---|
| 证券资料和日历 | 两个市场、保留前导零的证券代码、错误市场、反向日期窗口。 |
| 历史行情 | 日线、1 分钟、5 分钟分别与五种复权组合；核对传给终端的参数、时间标签、成交量换算。历史 Tick 和因子分页；只读缺口、有权补数后回读、无权补数。 |
| 实时行情 | 快照、订阅首帧、空闲心跳、回调推送的增量、按游标续读、修改订阅、旧版本退订、重复退订。不同证书的两个客户端使用相同订阅号，共享一个终端订阅，分别退出。 |
| 账户 | 资金、零可用余额、非空持仓、空及非空委托和成交、分页、错误账户绑定。 |
| 模拟交易 | 买卖限价单、价格档位与交易单位、只读证书、重复委托和撤单、业务号冲突、命令核查、过期、已成交后撤单。核对柜台替身的调用次数、方向、数量和价格。 |
| 交易回报 | 心跳、受理、部分成交、部分成交后撤单、全部成交、重复成交、外账户回报过滤、下单错误回调、按事件游标恢复。 |

`test_each_request_field` 从当前检出的全部 Proxy 服务描述递归展开请求字段，逐 RPC 对照参数用例。共享类型在每个使用它的 RPC 下分别核查。新增 RPC 或叶字段后，缺例会导致测试失败。在对应正常流程补上输入和返回值断言，同时在该测试中增加边界或错误用例。对于 Protobuf 无符号字段，负值及溢出由客户端拒绝，协议允许的上界会实际发送到服务端。

完整命令还运行上级目录已有的订阅租约回收、并发重试、未知委托核查、回报缺口和币种绑定等回归。Windows 命名共享内存、C++ 插件 DLL、wtpy 策略回调和券商终端行为有各自的验收入口。真实盘中行情与柜台业务回报的验收范围见[运行手册](../../../../docs/runbooks/qmt-proxy-wtpy.md)。

## 从 SDK 测量吞吐和延迟

在仓库根目录执行。进程只连接本次创建的本机 mTLS 实例，使用只读 SDK 凭据；每组推送有独立的终端队列和 SQLite 库。程序按行输出 JSON，遇到缺口会报告已产生和已送达的数量并以非零退出。

```shell
python -B tests/integration/qmt_cpp_adapters/mock_qmt/benchmark.py
python -B tests/integration/qmt_cpp_adapters/mock_qmt/benchmark.py --symbols 64 --concurrency 8 --rate 250 --updates 500
```

旧版基线（`1ae18f6e`，2026-12-05），macOS arm64、Python 3.11.9、回环 gRPC/mTLS、进程内 JSON 替身。快照每组 500 次 RPC，行情轮询周期 10 ms，每轮最多读取 128 条，Agent 行情缓冲最多 8,192 条。MB/s 以十进制 MB 计，快照统计 Protobuf 请求和回复，流统计收到的增量帧。TLS、HTTP/2 和内核开销另计。推送延迟从模拟终端发布一批更新前计时，到 SDK 收到该帧为止。

| 负载 | 完成速率 | Protobuf MB/s | P50 / P95 / P99（ms） | 观察 |
|---|---:|---:|---|---|
| 单证券快照，1 并发 | 1,789 RPC/s | 0.20 | 0.50 / 0.72 / 0.95 | 500 个请求完成 |
| 16 只批量快照，1 并发 | 855 RPC/s | 1.55 | 1.12 / 1.36 / 1.53 | 13,685 个快照/s |
| 16 只批量快照，4 并发 | 913 RPC/s | 1.65 | 4.18 / 5.96 / 7.73 | 14,605 个快照/s |
| 16 只持续推送，每只 100 次/s | 1,596 Tick/s | 0.16 | 8.83 / 14.84 / 17.54 | 完整收到 3,200 条，无重复或乱序 |
| 同样推送，同时查资金、订阅回报 | 1,600 Tick/s | 0.16 | 6.99 / 12.76 / 14.16 | 3,200 条完整；资金 1,697 QPS、P99 2.18 ms；45 个后续心跳 |
| 64 只批量快照，8 并发 | 353 RPC/s | 2.55 | 22.26 / 30.93 / 35.87 | 22,594 个快照/s |
| 64 只持续推送，每只 250 次/s | 9,446 Tick/s | 0.95 | 253.66 / 486.93 / 510.17 | 至游标失效，产生 20,288 条，交付 11,968 条 |
| 同样高压推送，同时查资金、订阅回报 | 9,258 Tick/s | 0.93 | 252.63 / 496.54 / 513.33 | 至游标失效，产生 19,840 条，交付 11,456 条；资金 P99 6.09 ms |

高压两组均收到 `OUT_OF_RANGE`。此负载目标为 16,000 Tick/s，而每 10 ms 取 128 条的理想上限约为 12,800 条/s，实际还要花时间转换、传送和处理。积压会先拉长尾延迟；行情队列溢出后 Agent 标记缺口，Proxy 使旧游标失效。需要重新取得快照基线，期间的逐次变化不能从新快照恢复。上述高压速率只统计失效前的交付。正式配对的 Agent 定时器、Proxy 轮询周期和 Windows 通道会改变实际容量。

这组旧版配对默认 Agent 按 100 ms 调度，Proxy 在每轮完成后再等 150 ms，每批至多 128 条。在这种旧调度下理想读取上限约 853 Tick/s，其他请求与 SHM 往返还会占用时间。优化版可连续续取满批，容量请按实测。这组旧版配对每笔源请求使用一次往返，默认等待队列为 32，超出容量会返回 `RESOURCE_EXHAUSTED`。单帧预算为 2 MiB。排查时分别看排队时间、每批条数、消费游标和错误码，按实际证券的峰值更新率复测。[配对默认值](../../../../src/QmtAdapters/proxy/pair.py) · [Agent 调度](../../../../src/QmtAdapters/agent/entry.py) · [单通道派发](../../../../src/QmtAdapters/shm/channel.py)

### Windows 跨进程共享内存

在 Windows 仓库根目录，用装有上述 Proxy 依赖的 Python 执行。脚本创建随机 SHM 名称、临时只读身份和独立 Agent 进程。Agent 加载正式入口，以模拟终端提供证券与账户数据。SDK、mTLS、Proxy、Windows 命名共享内存及握手均走实际实现。

```powershell
python -B tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py --samples 20 --updates 24
```

旧版基线（`1ae18f6e`，2026-12-05），Windows build 20348，Python 3.10.22，Agent 定时器 100 ms，行情轮询间隔 150 ms。四组均通过，进程退出码 0。按实际完成的 RPC 或交付的增量计算速率。

| 负载 | 完成速率 | SDK Protobuf MB/s | SHM JSON MB/s | P50 / P95 / P99（ms） |
|---|---:|---:|---:|---|
| 单证券快照，1 并发 | 6.64 RPC/s | 0.0008 | 0.00391 | 105 / 201 / 203 |
| 16 只批量快照，4 并发 | 8.43 RPC/s，135 个证券快照/s | 0.0153 | 0.03400 | 489 / 506 / 507 |
| 16 只推送，每只每秒 8 次 | 124.75 Tick/s | 0.0126 | 0.02910 | 96 / 193 / 202 |
| 同样推送，同时查资金、订阅回报 | 130.47 Tick/s | 0.0131 | 0.02756 | 192 / 409 / 413 |

两组推送均收齐 384 条，缺失、重复和乱序计数均为 0。混合负载同期完成 14 次资金查询（4.76 RPC/s，P95 210 ms），首个回报心跳后又收到 5 个心跳。推送延迟包含模拟数据从生产端进入 Agent 进程队列后的等待时间。SHM 列按完整场景内成功收发的 JSON 请求与回复累计，含同时运行的账户与内部轮询、快照预热或订退成本；SDK 流带宽只统计增量行情。两侧计数均不含传输封装。本次负载可用于回归对比，不能据此推断物理带宽上限或真实盘中行情峰值。

### Windows 分段压测

以下命令使用真实 SDK、临时只读证书、生产传输和宿主之外的模拟 Agent。`single` 逐一发送已预热连接的单证券请求，始终只有一个客户端请求在途。`spaced` 在独立请求之间插入确定性间隔，减少请求与定时器同相的偏差。计时从调用 RPC 开始，不含间隔、启动和握手。每个 SDK 快照都验证返回的证券代码，一个请求仍需实际访问 Agent。

```powershell
$Bench = 'tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py'
python -B $Bench --trace --market-only --samples 64 --workloads single spaced idle
python -B $Bench --trace --samples 64 --updates 48 --workloads single account same distinct batch stream mixed
python -B $Bench --trace --samples 64 --updates 128 --rate 32 --workloads mixed
python -B $Bench --trace --agent-ms 20 --market-only --samples 64 --workloads single spaced idle
python -B $Bench --trace --agent-ms 20 --samples 64 --updates 48 --workloads single account same distinct batch stream mixed
```

`--market-only` 完全移除账户后台采集；默认配对中，即便只有一次主动快照，回报采集仍占用同一通道。`same` 和 `distinct` 默认 4 个并发请求，每个请求只查一只证券。前者查同一只，后者轮换查询不同证券。`batch` 每请求 16 只证券，`stream` 只订阅行情，`mixed` 同时读取行情、资金和回报心跳。

探针使用 Windows 两进程共享的性能计数器，以每个请求的 UUID 关联各段。`queue_wait` 是请求进入共享通道 FIFO 到工作线程出队；`send_to_agent` 包括 Proxy 编码发送、Agent 等待回调和解包；`agent_process` 是 Agent 解包后至首次发回复前；`agent_window_wait` 是同窗子请求等到 Agent 开始执行的时间，`agent_send_retry_wait` 是首次尝试写槽至成功写槽尝试之间的时间，`reply_to_proxy` 包括最后一次回复编码、共享内存写读及 Proxy 解包。`trade_lock_wait` 单独计算交易锁的获取与被通知后重新获取，`sqlite_commit` 仅计算实际写事务的成功提交。`tick_to_poll` 从模拟终端实际发出 Tick 计至 Agent 摘取该 Tick。

各阶段单独统计样本数、P50、P95、P99，分位数不能直接相加。后台锁和提交在观察期内独立计数，不能作为每笔前台查询的耗时。零样本表示该阶段没有发生。SDK 端延迟包含 gRPC 派发和返回。无业务的 `idle` 模式用于观察提高唤醒频率的开销。CPU 按进程 CPU 时间除以墙钟时间，100% 表示使用一个逻辑核；Agent 在每轮回调采样，Proxy 和 SDK 运行在同一测试进程。

### 2026-12-05 单请求与压力对照

Windows build 20348、Python 3.10.22，SDK 经回环 mTLS 和独立进程的 Windows 命名共享内存访问模拟终端。旧版代码为 `1ae18f6e`。一次预热后计量 64 次快照，每次查一只证券，上一笔完成后才开始下一笔。分段探针包含预热调用；下表的 SDK 延迟和吞吐剔除了预热。

| 纯行情配对，持续串行 | SDK P50 / P95 / P99（ms） | 实际 RPC/s | FIFO P95 | 发出至 Agent 读到 P95 | Agent 处理 P95 | 回复至 Proxy 收到 P95 |
|---|---|---:|---:|---:|---:|---:|
| 旧版，100 ms | 99.894 / 104.242 / 104.571 | 9.94 | 0.039 | 98.049 | 0.112 | 5.014 |
| 新版，20 ms | 22.059 / 22.552 / 23.287 | 48.39 | 0.043 | 18.352 | 0.110 | 5.267 |
| 新版，10 ms | 11.838 / 12.192 / 12.819 | 96.91 | 0.041 | 8.094 | 0.117 | 4.955 |

分段单位均为毫秒。新版保持 100 ms 时，同场景 SDK P95 为 104.639 ms。在请求之间插入不同间隔、让请求落在定时器周期的不同位置，SDK P95 分别为旧版 100 ms 的 102.015 ms、新版 20 ms 的 23.061 ms 和新版 10 ms 的 12.533 ms。纯行情三组的交易锁与 SQLite 提交均为零次。降低单请求延迟主要来自更早进入 Agent 回调。10 ms 的第二轮对照与第一轮（串行 P95 12.319 ms）接近；短时 CPU 计时粒度不足以判定终端空闲开销。

启用后台回报采集时，前台仍一次只发一笔请求。快照 P95 从旧版 100 ms 的 202.981 ms 变为新版 100 ms 的 203.518 ms、新版 20 ms 的 41.363 ms；资金查询 P95 分别为 203.853、205.066 和 41.190 ms。旧版快照的 FIFO 等待 P95 为 102.096 ms，交易锁等待仅 0.003 ms。相同快照组的后台 SQLite 提交从 32 次降至 1 次；新版 20 ms 的快照 FIFO 等待 P95 为 19.248 ms。

混合压力按 16 只证券、每只每秒 32 条、共 2,048 条运行，同时持续查资金并订阅回报心跳。三组均收到全部 Tick，缺失、重复、乱序均为零。

| 混合负载 | Tick/s | SDK 行情 P95（ms） | Tick 在 Agent 队列内 P95（ms） | 资金 RPC/s | 资金 P95（ms） | SHM JSON MB/s |
|---|---:|---:|---:|---:|---:|---:|
| 旧版，100 ms | 324.77 | 2,397.485 | 2,326.802 | 4.92 | 208.607 | 0.07035 |
| 新版，100 ms | 467.22 | 474.942 | 398.663 | 3.65 | 312.214 | 0.09179 |
| 新版，20 ms | 504.30 | 162.748 | 145.208 | 36.69 | 48.343 | 0.12693 |

同为 100 ms 时，满批后立即续读缩短行情积压，同时资金查询分到的通道时间减少。20 ms 提供更多处理机会，两类负载一起改善。20 ms 混合负载复测的 Agent 和 Proxy/SDK 进程 CPU 时间分别为单核的 3.66%、14.28%。表中带宽是该组业务实际使用量。

回报压力使用 96 对外部模拟委托和成交、2 个 SDK 订阅者和 4 个并行资金读取者。旧版在跨页消费时返回 `UNAVAILABLE`。新版 100 ms 和 20 ms 均提交 192 条、交付 384 条，随后从中间游标重新读取 96 条；数据库中的下撤单命令为零。在 20 ms 组，回调至 SDK 的 P95 为 393.635 ms，其中回调至 Proxy 开始写入 P95 为 349.465 ms、开始写入至该事务提交为 3.219 ms、提交至 SDK 收到为 44.369 ms。锁等待 P95 为 0.333 ms，SQLite 真正执行提交的 P95 为 1.463 ms，共 4 次提交。100 ms 组回调至 SDK 的 P95 为 1,135.252 ms。该段回报测量从模拟 Agent 实际收到回调开始。

```powershell
python -B $Bench --trace --agent-ms 10 --market-only --samples 64 --workloads single spaced idle
python -B $Bench --trace --agent-ms 20 --rate 32 --updates 128 --workloads mixed
python -B $Bench --trace --agent-ms 20 --updates 96 --concurrency 4 --workloads reports
```

真实券商 QMT 的定时器精度、盘中终端负载和柜台耗时需要单独验收。这些测试使用模拟回调，未调用真实账户。

### 启用队首快照合并前的吞吐与排队

在上述 Windows 独立模拟 Agent 上，使用纯行情配对、同一 SDK 客户端、8 个 Proxy gRPC 工作线程以及 20 ms 回调周期。每档预热一次，再完成 256 个请求。每笔从 16 个证券代码中轮换查询 1 个，读完一笔后该客户端线程才继续。表中为 SDK 实际完成速率、端到端延迟和共享通道工作线程取到请求前的排队时间。

| 客户端并发 | 请求/秒 | SDK P95（ms） | SDK P99（ms） | 通道 FIFO P95（ms） |
|---:|---:|---:|---:|---:|
| 1 | 48.51 | 22.481 | 23.224 | 0.047 |
| 4 | 48.63 | 84.185 | 86.073 | 61.888 |
| 8 | 48.52 | 168.014 | 169.281 | 145.648 |
| 16 | 48.64 | 346.617 | 351.179 | 146.020 |
| 32 | 48.76 | 662.193 | 663.239 | 145.244 |
| 64 | 48.44 | 1327.908 | 1328.477 | 146.317 |

共享通道工作线程发送一笔后等待对应回复，Agent 每次回调最多处理一个请求。8 个工作线程全部占用后，更多调用还需要等待服务分派。FIFO 探针仅计已进入通道的请求；超过 8 并发后的端到端延迟持续增加，而 FIFO 排队 P95 保持在约 146 ms。服务分派前的等待未单独打点。该测试是闭环短时负载，64 并发档累计 256 个请求。

32 并发下，每笔查询相同证券时为 48.43 RPC/s、P95 669.439 ms；每笔查询 16 只证券时为 48.48 RPC/s、P95 692.238 ms，相当于每秒返回约 776 个证券快照。每笔轮换查 1 只证券时，旧版 100 ms 为 9.95 RPC/s、P95 3221.343 ms，新版 10 ms 为 95.03 RPC/s、P95 364.431 ms。十组共完成 2,560 笔计时请求，均核对返回证券，所有探针已发送请求均匹配回复。

```powershell
$Bench = 'tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py'
foreach ($Concurrency in 1,4,8,16,32,64) {
    python -B $Bench --trace --market-only --agent-ms 20 --samples 256 --concurrency $Concurrency --workloads distinct
}
python -B $Bench --trace --market-only --agent-ms 20 --samples 256 --concurrency 32 --workloads batch same
```

### 队首合并、历史大帧与共享内存原型的复测

快照优化在 Proxy 的共享通道出队时生效。队首只有一笔就直接发出；后续连续快照已排队时，将证券去重后向同一 Agent 读一次，并按各自证券集合分发报价和暂无报价项。遇到账户查询、订阅变更等其他操作即停止合并。SDK 请求量与 Agent 物理交换数可以直接在基准 JSON 中对照：

```powershell
$Bench = 'tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py'
python -B $Bench --trace --market-only --agent-ms 20 --samples 256 --concurrency 1 --workloads distinct
python -B $Bench --trace --market-only --agent-ms 20 --samples 256 --concurrency 32 --workloads distinct same batch
python -B $Bench --trace --market-only --agent-ms 20 --samples 256 --concurrency 64 --workloads distinct
python -B $Bench --trace --agent-ms 20 --concurrency 4 --samples 256 --updates 96 --workloads distinct mixed reports
python -B $Bench --trace --market-only --agent-ms 20 --workloads history
python -B tests/integration/qmt_cpp_adapters/mock_qmt/shm_slots_benchmark.py
```

`breakdown.<负载>.by_operation.GetSnapshot.queue_wait.n` 是逻辑请求出队次数，`send_to_agent.n` 是实际完成并匹配回复的物理交换次数。两者均含预热。SDK 的 `requests`、QPS、P95、P99 均剔除预热。多个逻辑请求合并后只有一对物理请求和回复时间戳。

`history` 从 SDK 读取 12,000 条合成 Tick，校验拆分后逐条返回的证券、时间、成交量以及各页冻结版本；再把相同数量的 Tick 放到单一毫秒，核对无法继续按时间拆分时返回的错误码。

`shm_slots_benchmark.py` 可单独在 macOS 和 Windows 运行。它使用两个进程、循环槽、序号与 CRC，分别比较 1 和 8 个槽，以及 5 ms 轮询和信号量通知。计时从生产者尝试取得空槽开始，包含等待消费者释放槽的时间。这是传输原型，未接入生产的帧鉴权、重连握手与 QMT 线程，所得带宽仅适用于给定的载荷和原型。

同一台 Windows 20348、Python 3.10.22、同一模拟回调 20 ms 的最终 A/B。每档 256 笔计时请求，另有一次预热。表中基线已经包含上一轮调度与 SQLite 优化，本轮唯一的快照路径变化为合并已排队请求。

| 快照负载 | SDK 请求/秒 | SDK P95（ms） | SDK P99（ms） | 含预热的逻辑请求 / SHM 交换 |
|---|---:|---:|---:|---:|
| 单请求，合并前 | 48.38 | 22.654 | 22.932 | 257 / 257 |
| 单请求，合并后 | 48.65 | 22.471 | 23.300 | 257 / 257 |
| 32 并发轮换证券，合并前 | 47.69 | 691.712 | 694.557 | 257 / 257 |
| 32 并发轮换证券，合并后 | 197.34 | 172.551 | 173.750 | 257 / 65 |
| 64 并发轮换证券，合并后 | 194.16 | 338.687 | 340.127 | 257 / 65 |
| 32 并发查同一只，合并后 | 192.84 | 169.122 | 171.059 | 257 / 65 |
| 32 并发每笔 16 只，合并后 | 183.43 | 180.943 | 185.226 | 257 / 67 |

32 并发轮换证券时，共享 FIFO 的逻辑请求排队 P95 从 169.608 ms 降到 21.732 ms。批量负载每秒返回约 2,935 个证券快照。单请求的物理交换次数不变，P95/P99 在两次短测之间有小幅波动。

保持旧配对的默认 100 ms 回调，新 Proxy 的 32 并发快照实测为 39.74 请求/秒，P95 为 811.949 ms。行情快照合并与定时器调节可以独立使用。

Mac 的 12,000 条历史 Tick 在 Agent 转换后共 2,796,895 字节，源回复触发 2 MiB 限制；Proxy 按时间平分成各 6,000 条的两次成功读取。Windows 独立 Agent 端到端复测以每页 128 条完整返回 94 页；同毫秒超限返回 `RESOURCE_EXHAUSTED`。增加传输槽数不改变单帧约束。

同版 Windows 混合负载收齐 1,536 条行情，无缺失、重复和乱序，同时完成 436 次资金查询和 23 个后续回报心跳。另一次突发模拟写入 192 条外部回报，两个 SDK 订阅者共收到 384 条，游标重放 96 条，命令表为零。Mac 和无影 Windows 分别运行 42 项接口回归，均通过。

独立进程原型每帧 64 KiB、512 帧，在无影的 5 ms 轮询下，1 槽与 8 槽分别为 12.57、1,124.67 MB/s；改用信号通知后分别为 894.28、1,287.47 MB/s。单槽通知的帧 P95 为 0.147 ms，8 槽通知为 0.500 ms；积压可提高吞吐，未保证更低的单帧延迟。原型未执行帧签名或券商回调，这些数值不能用于估算端到端 QPS。另一个 Windows 模拟调度实验允许每轮处理 4 条独立请求，32 并发时获得 127.20 RPC/s；相同实验中的队首合并获得 127.45 RPC/s，来源读取从 97 次减少为 25 次。该轮测试采用队首快照合并。下节单独比较正式认证通道的多槽表现。


### 正式认证通道的多槽与单槽对照

从 SDK 使用同一份合成数据，分别用 1 槽和 8 槽配对运行。负载 `account_burst` 每笔读取资金，`read_mix` 交替读取资金和不同证券的资料，`barriers` 在并发读取期间修改并关闭行情订阅。`--require-window` 会在多槽配置意外退回逐笔执行时使测试失败。

```powershell
$Bench = 'tests/integration/qmt_cpp_adapters/mock_qmt/windows_shm_benchmark.py'
python -B $Bench --trace --agent-slots 1 --agent-ms 20 --samples 128 --concurrency 32 --workloads single distinct account account_burst read_mix barriers
python -B $Bench --trace --agent-slots 8 --agent-ms 20 --samples 128 --concurrency 32 --workloads single distinct account account_burst read_mix barriers --require-window
python -B $Bench --trace --agent-slots 8 --agent-ms 20 --samples 128 --concurrency 64 --workloads account_burst read_mix --require-window
```

Windows 20348、Python 3.10.22，8 个 gRPC 工作线程，20 ms 模拟 Agent 回调，5 ms 共享内存轮询，含后台交易回报采集。各档 128 笔计时调用。请求速率单位为 RPC/s，P95 单位为毫秒。

| SDK 负载 | 单槽 RPC/s | 8 槽 RPC/s | 单槽 P95 | 8 槽 P95 |
|---|---:|---:|---:|---:|
| 串行快照 | 43.23 | 43.30 | 41.330 | 41.316 |
| 32 并发快照 | 175.93 | 177.38 | 193.144 | 191.015 |
| 32 并发资金 | 45.45 | 116.84 | 719.692 | 295.777 |
| 32 并发资金与证券资料 | 45.81 | 122.10 | 719.105 | 298.481 |
| 并发读时修改、关闭订阅 | 40.10 | 98.19 | 819.630 | 354.376 |

快照两项取引入读窗口时的初次对照；资金、资料和订阅变更取故障恢复修复后的最终验收。资金负载中，单槽阶段实际发送 138 帧并收到 138 帧，8 槽阶段发送 31 帧并收到 134 帧，包含预热及同阶段后台工作。64 并发下，8 槽资金和混合查询分别为 116.01、116.05 RPC/s，P95 分别为 549.202、538.151 ms。检查 `breakdown.<负载>.wire` 的 `request_frames`、`response_frames`、`windows`、`max_window` 以及同一负载的 `unmatched_sent_requests`，可区分实际多帧交付与快照去重。短测数据取决于负载组合和可用工作线程。

使用目标 SDK 清单和许可证，可进一步验证新配对实际生成的 `strategy.py`。下面命令在目标 CPython 3.6.8 的独立进程中提供模拟 ContextInfo，每次生成并销毁一份临时配对。

```powershell
$Smoke = 'tests/integration/qmt_cpp_adapters/mock_qmt/frozen_pair_smoke.py'
foreach ($Slots in 1,2,4) {
    python -B $Smoke --sdk "$Materials/sdk.json" --license "$Materials/CPYTHON-LICENSE.txt" --agent-slots $Slots
    if ($LASTEXITCODE) { throw "冻结配对验收失败，回复槽数 $Slots" }
}
```

### 单独调整 Proxy 检查回包的间隔

固定 8 个回复槽、20 ms 模拟 Agent 周期。纯行情配对串行查询各预热一次，再计量 96 笔快照。将 `--shm-poll-ms` 从 5 调到 1，回复写槽至 Proxy 收到的 P95 从 5.066 ms 降至 1.380 ms，SDK 端到端 P95 从 22.872 ms 降至 21.608 ms，吞吐分别为 48.21 和 48.26 RPC/s。Proxy 与 SDK 合计单核占用从 10.08% 增至 11.63%。分散到不同定时器位置发送时，两档端到端 P95 分别为 23.214 和 23.054 ms。更密的检查缩短了回包等待，串行吞吐仍受 Agent 回调频率限制。

```powershell
foreach ($PollMs in 5,1) {
    python -B $Bench --trace --market-only --agent-ms 20 --agent-slots 8 --shm-poll-ms $PollMs --samples 96 --idle-seconds 12 --workloads single spaced idle
    python -B $Bench --trace --agent-ms 20 --agent-slots 8 --shm-poll-ms $PollMs --samples 96 --concurrency 32 --workloads account account_burst read_mix --require-window
}
```

冻结 Agent 在已核验的 CPython 3.6.8 模块集合内使用 `mmap`。该集合未提供 Windows 命名事件所需的原生接口，多槽版本继续用定时回调和共享内存轮询发现新帧。上文信号量原型的测量只对应原型本身。

### 单次轮询连续返回积压行情

`quote_burst` 先从 SDK 订阅 16 只模拟证券并取得快照，再一次注入 64 轮、共 1,024 条增量。SDK 逐条核对证券、时间戳、累计量与批次游标，收到末条后再等心跳排除重复交付。计时从触发注入至收到对应 Tick，包含等待下一轮行情轮询的时间。单个业务回复帧仍最多包含本配置的 128 条；`max_quote_frames` 表示同一个物理请求实际返回了几帧。

```powershell
foreach ($Slots in 1,8) {
    python -B $Bench --market-only --trace --agent-slots $Slots --agent-ms 20 --shm-poll-ms 5 --workloads quote_burst
}
python -B $Bench --trace --agent-slots 8 --agent-ms 20 --concurrency 4 --updates 96 --workloads mixed reports history barriers read_mix --require-window
```

多槽模式对首次轮询时已排队的行情授予有限数量的回复帧。Agent 可以连续写空槽，Proxy 逐帧发布订阅游标；空队列会结束这次轮询，随后到达的行情进入下次轮询。环满时续写待发帧；断线、坏帧及原生行情丢失会让已有游标失效。测试覆盖迟到原生订阅回调与退订失败重试，以及旧连接关闭时暂停在入队步骤的模拟交易请求。

最终版 Windows 模拟行情做了三轮交替顺序的对照。每轮独立生成配对身份，单槽和 8 槽均交付 1,024 条 Tick。表中取三次实测的中位数；范围列给出最慢和最快一轮。

| 回复槽数 | Tick/s 中位数（范围） | SDK 行情 P95 中位数（范围，ms） | 单次轮询最多回复帧 |
|---|---:|---:|---:|
| 1 | 3,382（3,314–3,417） | 302.8（299.7–309.0） | 1 |
| 8 | 5,624（4,758–5,739） | 182.1（178.4–215.2） | 8 |

同版混合负载收齐 1,536 条模拟行情；回报采集提交 192 条、两个订阅者共收到 384 条，再从游标重放 96 条，命令表为零。历史负载从 SDK 完整读回 12,000 条 Tick（94 页）。Mac 与 Windows 各通过 63 项适配器回归，Windows 另通过 5 项原行情传输回归。冻结策略在目标 3.6.8 进程执行：4 条回调行情在 1、2、4 槽下分别以 4、2、1 个源请求传完，并成功退订。这些测试使用模拟行情和账户。

## Proxy 后台采集间隔对照

在同一台 Windows 上分别解压固定间隔版与自适应版，两版使用相同的测试脚本。按固定 → 自适应、自适应 → 固定的顺序串行执行，两轮配对的随机种子分别设为 1471 和 2393。每次运行生成临时配对并建立行情和交易回报两个只读 SDK 流。

```powershell
# $Bench 指向本次被测源码中的 windows_shm_benchmark.py
python -B $Bench --workloads cadence --samples 64 --rate 40 --idle-seconds 20 --agent-ms 20 --agent-slots 8 --shm-poll-ms 5 --cadence-seed 1471
```

每次试验先记录 20 秒只有心跳时的 CPU，再分别注入 64 条间隔行情与 200 条持续行情。间隔行情在连续四次空行情查询后，按覆盖整个 150 ms 空闲周期的随机相位注入；持续行情按每秒 40 条发送。两个进程使用同一 Windows 性能计数器，分别记录注入排队、模拟终端回调到 SDK 接收，以及从注入到接收的总时长。逐笔回调到 SDK 的样本保存在 `callback_to_sdk_samples_us`，合并同版本样本后取最近秩 P95。空闲 CPU 按进程 CPU 时间除以实测墙钟时间计算，100% 表示占用一个逻辑核；Proxy 和 SDK 客户端在同一进程内。每轮另注入一笔外部模拟委托及其成交，核对独立回报流上的顺序与游标。

无影 Windows build 20348、Python 3.10.22 四轮均通过。延迟从独立模拟 Agent 触发行情回调前计到 SDK 收到该条 Tick。CPU 按两轮实测空闲时长加权，模拟 Agent 单列。

| 指标 | 固定 150 ms | 自适应，空闲上限 150 ms |
|---|---:|---:|
| 空闲后首条行情 P95，每版 128 条 | 148.88 ms | 147.35 ms |
| 持续行情 P95，每版 400 条 | 147.30 ms | 27.16 ms |
| 空闲 Proxy 与 SDK 合计 CPU，占一个逻辑核 | 0.469% | 0.234% |
| 空闲模拟 Agent CPU，占一个逻辑核 | 0.078% | 0.078% |
| 持续行情时实际行情源查询次数/秒，两轮均值 | 6.59 | 31.00 |

两轮自适应的持续行情 P95 分别为 27.15、27.16 ms，固定版分别为 147.30、146.44 ms。空闲时每秒行情查询约 6.4–6.6 次，两版回报查询均约 6 次。首条外部行情仍受 150 ms 空闲上限影响。空闲 CPU 的绝对值很小，每版只采了两个 20 秒窗口，可据此判断本轮空闲开销，长期 CPU 节省比例仍需更长采样。两版每轮均逐笔收齐 264 条行情并按序收到两条模拟交易回报。此次工作负载验证回报顺序与心跳，延迟样本只统计行情。自适应版在 Windows 和 macOS 各通过 66 项适配器回归。

### 只读交易回报延迟

将上述命令的 `--workloads cadence` 改为 `--workloads report_cadence`。行情与交易回报两个 SDK 流保持在线，模拟终端逐条交替触发外部委托回报和成交回报。同一笔的委托和成交共用模拟柜台委托号。压测只订阅回报，相邻回调按负载间隔触发。

空闲首条的每次注入须先观察到 Agent 连续四次返回空的 `PollTradeReports`。在实测空闲轮询周期内分散注入时刻，另外以每秒 40 条持续发送。计时从模拟 Agent 调用对应回调前一刻，到 SDK 读到同一条流消息为止，覆盖共享内存传输、Proxy 采集、SQLite 提交和 gRPC 投递。每轮通过独立的只读 SQLite 连接核对全部事件游标及顺序，并确认交易命令表计数为零。

无影 Windows build 20348、Python 3.10.22，模拟 Agent 独立进程，20 ms 回调、8 个槽位、5 ms 共享内存扫描。使用两组相反的运行顺序，每版合并两轮逐笔样本后计算最近秩 P95。

| 场景 | 每版样本 | 固定 150 ms | 自适应，空闲上限 150 ms |
|---|---:|---:|---:|
| 空闲后第一条外部交易回报 | 128 | 149.66 ms | 151.06 ms |
| 每秒 40 条持续回报 | 400 | 150.93 ms | 28.30 ms |
| 其中，持续委托回报 | 200 | 151.17 ms | 28.25 ms |
| 其中，持续成交回报 | 200 | 150.71 ms | 28.30 ms |

持续流量下，Agent 每秒实际收到约 6 次或 24 次回报采集请求（固定或自适应）；空闲时两版都约 6 次。四轮共交付 1,056 条外部模拟回报，逐条核对委托号、成交号和持久游标，四个独立命令表均为零。该计时从 Agent 回调入口开始，券商将回报送达 QMT 的时间需在真实终端另测。
