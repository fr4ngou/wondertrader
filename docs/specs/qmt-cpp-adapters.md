# QMT Proxy 与客户端 SDK 接入设计

gRPC 接入在 `src/QmtAdapters` 独立构建。配对、启动和数据来源验收见 [Windows 操作手册](../runbooks/qmt-proxy-wtpy.md)。QMT Proxy（QMT 接入代理）提供行情、历史和账户交易服务。使用者可以是 WT 插件、自己的实盘程序或研究脚本。

## 进程与依赖

```text
WT / wtpy → WT C++ 适配器 ─┐
                          ├→ 客户端 SDK ↔ gRPC / Protobuf ↔ QMT Proxy ↔ 命名共享内存 ↔ QMT Agent ↔ 券商 SDK
独立策略或历史采集程序 ────┘                                │
                                                    通信 Journal
```

| 组件 | 接口与职责 |
|---|---|
| 客户端 SDK | 随调用方进程运行。封装连接认证、能力检查、分页、事件游标、超时和原命令核查，返回框架无关的业务数据。 |
| WT 适配器 | 依赖 SDK。行情和交易通过 `IParserApi`、`ITraderApi` 两个 DLL 接入；实盘历史通过 `IHisDataLoader` 接入 Reader，回测历史通过 `IBtDataLoader` 接入 Replayer。两个历史入口复用同一套 QMT SDK 后端，由各自宿主装配。WT 类型、证券代码转换、回调与引擎生命周期都在适配器内处理。 |
| QMT Proxy | 独立 Python 进程。在 QMT 所在 Windows 电脑上提供 gRPC 服务，默认监听回环地址，跨机部署显式配置内网监听端点，拥有配对会话、共享内存外侧端点、通信 Journal 和事件重放。行情实例与账户实例按配置分别绑定。 |
| QMT Agent | 通过生成的 `strategy.py` 进入 QMT，持有共享内存内侧端点和券商 SDK 订阅句柄。命名共享内存是本设计进入 QMT 的唯一进程间通道。 |

每个部署实例指定一个进程管理者。WT 部署沿已有运行体管理 Proxy；独立部署由本机启动入口按配对配置管理 Proxy。SDK 只打开和关闭自己的客户端会话，使用端无需安装 WT 或 wtpy。[架构决策](../architecture/adr/0037-qmt-proxy-sdk.md) · [现有配对与部署](../runbooks/qmt-connection-onboarding.md)

Proxy 的 `workers` 是 gRPC 工作线程总数。行情推送和交易回报共用最多 `workers - 1` 个线程，满额时新的读取流收到 `RESOURCE_EXHAUSTED`，已有流及普通 RPC 继续服务。释放一个流后可重新订阅读取。一个同时保持行情流与回报流的实例至少配置 3 个线程。

Agent 的终端回调由私有配对输入 `agent_tick_ms` 指定，是单位为毫秒的正整数，省略时使用 100。该值在生成 Agent 时冻结，真实回调粒度由 QMT 终端决定。一次命令始终只处理一次，缩短回调周期不改变超时、授权和交易恢复语义。

同一 Proxy 来源上，SHM 工作线程可将队首连续且已获准的 `GetSnapshot` 合并为一次去重证券读取。单笔立即发出；遇到其他操作即停止合并。每个调用者只收到原证券集合的结果，并保留独立截止时刻。合并的已知源回复超限或内容有错时按原请求隔离读取；连接丢失时结束当代请求。

新配对可在私有来源 profile 设置 `agent_slots`。缺省或填 1 时沿用单槽逐笔协议，2 至 16 对应内置共享内存 v2 的 Agent 回复槽数。Proxy 发请求的方向仍使用一个槽。两端在握手中核对布局和配对身份，每代连接独立维护读写序号。Agent 按序发布到空槽，槽满后在后续回调继续，Proxy 按序读取并释放。单帧沿用原有大小和鉴权。

配对参数 `shm_poll_ms` 控制内置共享内存阻塞等待期间相邻两次检查的间隔，单位毫秒，取 1 至 50 的整数，默认 5。Agent 仍在 QMT 原策略线程随定时回调推进。缩短 Proxy 的检查间隔会增加等待期间的唤醒次数，其效果应与 Agent 定时器周期分开测量。

多槽配对允许将已经连续排队的小型独立只读请求放入同一个传输窗口。首批能力为资金查询和证券资料查询。每个子请求保留独立的身份、截止时刻、结果或错误。Agent 在发起第一笔业务调用前校验整个窗口，之后在策略线程按序处理。每个结果独立占一个回复帧。遇到交易指令、订退、回报游标、历史查询或其他操作时结束窗口，前序窗口完成后才处理后续请求。无积压的单笔请求立即走原路径。断线后未确认的读请求按原调用返回失败，Proxy 不跨代重放窗口。

行情积压通过独立的有界读取处理。多槽配对的 Proxy 发起一次行情轮询后，Agent 可连续写出已在队列里的多个行情批次。每帧有独立的身份校验、顺序和结束标记。当前积压读完或达到协商窗口上限即结束本轮，将通道交还其他操作。Proxy 按原批次顺序更新订阅游标，续读和退订仍由原订阅所有者协调。中途丢失连接、来源溢出或帧不完整时走行情失效与重新取快照路径，不能把部分结果标为完整。

每次原生行情注册都有独立的回调身份，退订先撤销该身份并移除这只证券尚未派发的行情。再次订阅同一代码时，延迟到达的旧回调也会被丢弃。断线时若原生退订失败，原策略线程保留句柄，按已配置的重连间隔重试，清理完成后才与新一代 Proxy 握手。Proxy 在推进任何订阅的批次游标前检查整批来源行情；坏帧使该行情代次失效，维护线程可在后续轮询重新接入。SHM 的业务准入和代次关闭共用同一把锁。断线时队列里尚未派发的请求立即失败，后续连接使用自己的请求。

Proxy 的行情和交易回报采集分别维护自适应间隔。行情以 `quote_poll_seconds` 为空闲上限，回报使用 `trade_report_poll_seconds`（省略时沿用既有默认值），同时预留半个来源新鲜度窗口。读到业务数据后，下一次普通采集间隔为各自上限的 1/8，随后每次空读将间隔加倍，直到上限。行情以本次开始时刻计时，满批时释放源访问权后立即排队续读。有效订阅变化可唤醒行情采集，有可能产生回报的本地命令派发可唤醒回报采集。外部自然发生的行情或回报仍由下一次采集发现。回报和源检查点共同提交后唤醒等待读者，空轮询维护源新鲜度，游标未变时跳过检查点写入。一次收集到部分回报并推进持久游标时，继续读取下一页；订阅者可消费已提交的回报并等待下一页。只有追上来源末尾才能发送就绪心跳；来源失败或采集超时仍按不可用处理。源请求尚未进入本地队列时对外返回拥塞，历史加载器仅针对来源帧超限按时间拆分。


### 多个 WT 跨网络连接同一 Proxy

WT-A 与 WT-B 可以位于不同机器，显示名称也可以相同。两台 WT 的 SDK 连接配置中的同一个 Proxy 端点，各自验证服务端证书及目标主机名。Proxy 在 QMT 主机的受控内网地址上接受双向 TLS 连接，校验客户端证书。只有 SDK 到 Proxy 的 gRPC 跨网络；Proxy 与 QMT Agent 的命名共享内存始终在同一台 Windows 主机。远程 WT 的启停只管理自己的连接。

1. **创建实例身份。** 各 WT 首次初始化 SDK 时，在配置指定的实例私有状态目录原子创建并持久保存一个随机 UUIDv4，作为 `client_id`。落盘成功后再联网。Parser、Trader 或多个 SDK 对象并发初始化时采用同一份成功创建的记录；重启或换 IP 继续读取它。复制部署到新实例时只复制程序和模板，目标实例首次初始化生成自己的 ID，使用独立凭据。已有实例身份文件损坏时报告错误，通过恢复原记录或重新登记处理。
2. **绑定凭据。** 首次生成的 ID 可在建连前取得，由部署方将其与该实例受信任的客户端证书身份登记在 Proxy。服务端按持久的登记关系解析每次 RPC 的调用方；任意有效客户端证书都不能自行认领请求中填写的 ID。每个受信凭据只对应一个实例。按授权更新凭据绑定后可轮换证书，原 `client_id`、订阅与游标继续沿用。
3. **校验订阅归属。** 在同一 Proxy 实例内以 `(client_id, subscription_id)` 为键。`SetSubscription`、`WatchTicks`、`CloseSubscription` 复用同一个 [Subscription](../../proto/qmt/proxy/v1/market.proto) 消息。先认证，再验证消息中的 `client_id` 与凭据绑定一致，再查订阅、版本及游标；响应中的句柄带回同一实例 ID。游标限于所属实例、订阅、修订及来源代次。其他业务 RPC 直接从已认证连接解析实例，继续按各自的资源与账户权限准入。
4. **异常与兼容。** mTLS 握手失败时不进入业务 RPC；已认证但未登记或冒用另一实例 ID 时拒绝访问。订阅请求缺少 ID 或格式错误返回 `INVALID_ARGUMENT`，身份不匹配返回 `PERMISSION_DENIED`。草案在原消息上追加字段 3，已发布字段号保持稳定；使用此前草案生成的订阅客户端须更新后方可接入。此设计只改变 gRPC 入口的部署与身份契约。

跨机验收使用两套同名 WT、独立私有状态和凭据，共连一个测试 Proxy。核对首次并发初始化只产生一个 ID、重启复用 ID、独立部署生成不同 ID。两端故意使用相同的订阅 UUID，验证不同证券集合、游标和退订分别生效；再用 A 的凭据请求 B 的句柄，确认在查询或修改 B 的状态前拒绝。重启 A 后用原 ID 和已保存的订阅进度恢复，核对 B 持续收行情。

### 多个策略系统共享行情

Proxy 将已完成的显式关闭按 `(client_id, subscription_id)` 和修订号登记在配对目录的 SQLite 索引。迟到的创建在重启后仍会被拒绝。活动订阅和重放队列保存在内存，普通断流到期后由 SDK 按恢复流程使用新的远端订阅 ID。取消行情流会唤醒等待心跳的工作线程并启动重连宽限期。

行情和账户回报流在交付每帧前核对当前客户端登记。轮换后的旧凭据、已失去账户绑定的读取流会在下次发送数据或心跳时结束；传输层已经交付的帧可能仍在客户端缓冲中。

**WT 已支持同一 CTA 引擎内的多策略订阅。** 加载原生行情插件时，`ParserAdapter` 根据合约或交易所过滤配置生成去重的合约集合，向 Parser 订阅。策略调用 `stra_sub_ticks()` 时，引擎把策略 ID 登记到对应证券的订阅表。同一只股票的一条 Tick 到达后，CTA 引擎查表，分别调用各订阅策略的 `on_tick()`。因此两个策略可以共用一个 Parser 的行情输入。[Parser 初始化](../../src/WtCore/ParserAdapter.cpp) · [策略订阅入口](../../src/WtCore/CtaStraBaseCtx.cpp) · [引擎订阅表](../../src/WtCore/WtEngine.cpp) · [CTA 分发](../../src/WtCore/WtCtaEngine.cpp)

**QMT Proxy 多订阅的目的是让独立运行的策略系统共享同一行情源。** 例如，WT 内的策略 A、B 共用一个 Parser，另有独立 Python 程序 C，三者都需要 `600000.SH`。按本设计，Proxy 只管理 WT Parser 和 C 这两个直接订阅者，Agent 可以复用覆盖该证券的一个 QMT 订阅。Proxy 把行情分别交给 Parser 和 C，WT 再分给 A 和 B。WT Parser 关闭自己的订阅时，C 仍可继续接收。各系统用独立身份和游标订阅、退订与重连；需要独立启停时，在 QMT 主机独立部署 Proxy。

- **订阅归属。** Proxy 用已核验的客户端实例 ID 和订阅 UUID 查找证券集合、修订号与流游标，逐次校验读取、修改和关闭权限。主体从已认证的连接取得。同一证券的订阅者保存为集合，重试相同修订无需增加引用。
- **源订阅复用。** Proxy 只合并同一授权行情源、行情口径及覆盖范围内的需求。Agent 按来源会话和实际订阅范围持有 QMT 句柄。如果源按沪市订阅，释放条件要检查该范围内所有证券。关闭最后一个逻辑订阅后才释放为这些消费者动态建立的源订阅。固定配置的源订阅沿自身生命周期释放。源订阅的建立、释放和重建按会话串行协调，释放期间新增需求时按最新集合重新接线。
- **分发与恢复。** 一批行情按各订阅的授权集合过滤；每个订阅各自推进游标。某个客户端落后时只向它报告缺口，源端丢数据时通知所有受影响的订阅。客户端断线可用原身份、UUID、修订号及游标续读。Agent 重连后为仍有需求的范围恢复源订阅，旧会话句柄随旧会话失效。

#### 当前 SDK 客户端全部退订

`client.market.unsubscribe_all()` 是 SDK 本地方法。每个客户端对象独立登记自己创建的订阅 UUID 和当前修订号，包括断流后仍需接续的订阅。Proxy 保存每份订阅的已认证实例 ID 与订阅 UUID；可读名称可用于日志，授权和查找使用稳定身份。两个 SDK 对象即使共用一份系统凭据，也各自维护自己的订阅清单。需要由服务端强制隔离的策略系统使用独立认证主体。

调用开始时 SDK 取本对象已有订阅的快照，逐份调用现有 `CloseSubscription`；空清单直接成功。对同一 UUID 串行处理在途变更和关闭，按已确认的修订关闭。快照之后新建的订阅留给下一次调用。确认关闭后才移除本地记录；单项超时或失败时继续关闭其余项，返回未确认的 UUID 及原因，保留原身份供重试。不同 SDK 对象的清单、Proxy 上的其他订阅和仍被共用的 QMT 源句柄各自保留。

验收时让同一主体下的 SDK 对象 A、B 和另一主体的 C 都订阅同一证券。A 建立两份订阅并执行全部退订，核对 A 的两份订阅关闭、B 和 C 持续收行情。再模拟其中一次关闭丢回复，验证其余关闭成功、原版本可幂等重试。

验收使用 WT 与独立程序两个消费者，同时订阅同一证券，核对替身 Agent 实际建立的源订阅数。让 WT 退订并重复关闭，核对另一程序仍收到后续 Tick；再让其断线续读并尝试访问 WT 的订阅，核对游标连续性与身份隔离。最后关闭独立程序的订阅，核对动态源句柄只释放一次。按市场订阅时另保留一只仍被订阅的同市场证券，确认市场句柄持续有效。行情共享只涉及数据分发；账户查询、交易回报和写命令仍按账户绑定及操作权限分别准入。

#### 断线后的行情订阅回收

主动调用 `CloseSubscription` 时立即移除这份行情需求。若关闭先于创建到达同一 Proxy 进程，Proxy 也按客户端和订阅 UUID 记录已关闭的修订，拒绝该 UUID 随后迟到的创建。对于意外断线，Proxy 在 `WatchTicks` 的服务端 RPC 结束或取消时移除对应的活动流。通道静默失联时，由服务端 gRPC keepalive 通过 HTTP/2 PING 检测对端，超时关闭连接后沿用同一流结束处理。行情消息中的 `Heartbeat` 用于向消费者报告流空闲。客户端业务线程是否及时消费数据，按游标进度和队列积压观察。[gRPC keepalive](https://grpc.io/docs/guides/keepalive/) · [gRPC 取消语义](https://grpc.io/docs/guides/cancellation/)

同机部署建议将服务端连接探活间隔设为 60 秒、探活超时设为 20 秒，行情订阅的重连宽限期默认设为 120 秒，均作为实例级可配置值。这些是设计起始值。宽限期由 Proxy 在该版本最后一条活动流结束时用单调时钟单独计时；已建立但从未打开读取流的版本从建立时计时。两分钟为 SDK 退避重试和同机策略进程重启留出时间，部署验收时用实际重启耗时与源订阅资源预算复核。

宽限期内以原身份重新打开 `WatchTicks` 即取消该次回收，并按已处理游标续读；游标超出保留范围时重建快照。到期回收与重连串行处理，回收前核对订阅版本、本次断流代次及是否仍无活动读取流。若到期先完成，则只移除该份订阅；客户端收到 `NOT_FOUND` 后使用新 UUID 建立订阅并获取快照。其他消费者仍有需求时保留共用的 QMT 句柄。该规则只管理行情资源，账户内的委托、未决命令和持久回报继续沿原身份核查。

用可控时钟验收宽限期内重连、超期回收及旧定时任务晚于重连到达三种情况；再覆盖建订阅后客户端即崩溃，以及两个消费者中只有一个超期的情况。

#### SDK 自动续订与行情重放

SDK 保存本客户端的订阅意图，Proxy 维护服务端实际生效的订阅。SDK 按目标 Proxy 和持久的客户端实例 ID 分开记录每份订阅的 UUID、期望证券集合、已确认修订号、尚待确认的变更或关闭操作，以及最后完整处理的批次游标。只恢复网络连接时可保存在内存；需要跨进程重启恢复时，持久化这些记录，在发出变更或关闭请求前先保存对应意图。收到主动退订请求即停止自动续订，关闭回复丢失时只继续核查或重试关闭。

通道恢复后对每份仍需要的订阅串行恢复。若有响应丢失的 `SetSubscription`，先用原 UUID、修订号和原集合幂等重试。对已确认的版本，直接调用 `WatchTicks` 校验订阅并打开流，省去先列举或查询再开流的一次往返。

| Proxy 对续读的响应 | SDK 的动作 |
|---|---|
| 订阅有效，游标有效 | 从已处理批次之后重放，随后进入实时推送。一批只处理一部分就断线时，整批可能再次交付。 |
| `NOT_FOUND`，在原实例和已授权身份下确认原订阅已失效 | 再核对本地仍有订阅意图，用新 UUID、修订号 1 和完整期望集合建立订阅，从新快照开始。 |
| `OUT_OF_RANGE`，原订阅仍在但游标已过期 | 报告行情缺口，沿同一订阅和修订号，以空游标重新获取基线。 |
| 暂时不可达或超时 | 保留原身份与进度，退避后重试。权限错误或无法由本地待确认变更解释的修订冲突交给调用方处理。 |

120 秒宽限期只控制订阅资源的保留时间。逐批补回还要求 Proxy 在断线期间持续收到源行情，并在其回放缓冲内保有从该游标至当前的连续批次。订阅失效、游标过期或源端中断导致连续性无法证明时，SDK 先向策略通知行情缺口，再重新获取快照，待 `snapshot_complete` 后继续实时交付。历史快照可按已核实的覆盖另行查询，最新快照和分钟 K 线都无法还原期间每一次行情变化。

验收以替身源的已知批次序列为基准：在客户端断线期间继续生产，验证从最后已处理批次之后有序补齐并接上实时；再让回放缓冲在宽限期内淘汰该游标，验证策略先收到缺口通知，再收到新快照。

## SDK 的交付与用法

对外采用一套版本化的 Protobuf 契约与 gRPC 服务。C++ 和 Python 从同一组 `.proto` 生成消息和客户端存根，各语言 SDK 封装连接、错误、游标和生命周期。首个交付为可独立链接的 C++ 库，Python 包使用同一组脱敏样本验证。SDK 对外提供的行情、历史、资料、查询和交易方法都走同一套协议。现有签名 HTTP 入口用于已部署的调用方，新 SDK 直接连接 gRPC。新配对使用独立的 SHM 身份、权限和交易 Journal，旧配对继续服务原调用方。

| 调用形态 | 业务及返回 |
|---|---|
| 一次请求、一次响应（unary RPC） | 能力、快照、证券资料、账户四查询、历史分页与 K 线查询内的可选补数、下单、撤单和按命令 ID 核查。大结果按页返回。 |
| 一次请求、服务端持续推送（server streaming RPC） | 行情订阅推送有序 Tick 批次，交易回报按游标重放后继续推送；SDK 可在本地提供逐条或逐批回调。客户端变更订阅集合或结束订阅使用同一服务的 unary RPC。 |

- **连接。** 调用方提供目标 Proxy 端点、实例私有状态目录及凭据引用。Proxy 将已认证的客户端实例映射到配对实例、账户和操作权限。证书的发放与轮换纳入独立部署验收。SHM 密钥及券商登录资料由部署端持有。
- **写命令。** 发起前保存原命令 ID，代理按绑定身份、命令 ID 和规范化业务字段核对重复提交。Protobuf 序列化字节不作为业务等价的依据。同一调用方及账户绑定的 client_order_id 只对应一次下单，换命令 ID 不能重复派发；对同一原单有在途或未知撤单时也禁止换 ID 再撤。提交和撤单关闭应用级自动重试及并行重发，RPC 超时或断开后沿原 ID 查询。RPC 成功仅说明取得了该方法的回复，委托与成交状态由业务字段及回报表达。
- **公共类型。** 证券统一使用 QMT 完整代码，如 `000001.SZ`。Tick 和 K 线声明行情时间及其时区、交易日、周期、价格、数量和金额单位。交易操作使用调用方命令 ID、账户绑定、券商委托号、成交号和事件游标。WT 结构体以及其他框架的订单对象仅在各自适配层出现。
- **独立实盘。** 程序通过 SDK 订阅 Tick、查询账户，在配对和账户授权范围内提交命令、核查结果并消费回报。策略逻辑、风控和订单归属由调用方负责。SDK 保留未知结果和原命令身份。
- **独立回测。** 数据准备程序通过同一 SDK 分页读取历史，保存来源、区间、复权口径与版本。回测引擎读取该份数据，自行推进时钟、模拟撮合、计算费用和收益。使用已保存数据回放时可以离线运行。

## SDK v1 接口

协议包为 `qmt.proxy.v1`。各服务复用同包业务消息、[公共值类型](../../proto/qmt/proxy/v1/common.proto) 及 Protobuf 标准库。行情与交易回报使用不同游标。凭证由连接认证传递，账户绑定字段只用于选定和核对授权账户。

| 服务定义 | 调用顺序和消费语义 |
|---|---|
| [MarketDataService](../../proto/qmt/proxy/v1/market.proto) | `SetSubscription` 提交完整证券集合及版本，`WatchTicks` 先发快照再发增量。收到 `snapshot_complete` 才完成基线，暂无快照的证券在该帧列明。变更集合成功后旧版本的流以 `FAILED_PRECONDITION` 结束，客户端用新版本从空游标重建。临时断开保留版本，主动退订调用 `CloseSubscription`。独立调用 `GetSnapshot` 读取指定证券的最新缓存，不创建订阅或游标。 |
| [HistoryService](../../proto/qmt/proxy/v1/history.proto) | `QueryBars`、`QueryTicks` 均按左闭右开窗口返回有序数据页。续页令牌固定原查询、来源版本和准确位置，同毫秒多条 Tick 仍可跨页。调用方检查各页缺口并读到空令牌。休市可成功返回空集。历史 Tick 指行情快照，`QueryAdjustmentFactors` 返回生效日和源端复权系数；逐笔成交另行定义。K 线补数沿用 QueryBars 的 allow_download_if_missing 开关。原有一分钟、日线枚举值保持不变，五分钟使用新值。 |
| [OrderService](../../proto/qmt/proxy/v1/orders.proto) | 首版覆盖人民币股票与 ETF 现金限价委托。下单和撤单分别分配 UUID，发出前保存。`PlaceLimitOrder`、`CancelOrder` 成功返回持久命令的当前收据；相同身份与规范化内容返回同一命令记录，不再派发，相同身份内容冲突返回 `ALREADY_EXISTS`。撤单须同时关联原下单 UUID 及券商委托号。超时后调用 `GetCommand`。 |
| [TradeReportService](../../proto/qmt/proxy/v1/reports.proto) | `WatchTradeReports` 在同一条流里先重放再实时交付，按账户 Journal 顺序提供委托、单笔成交或拒绝。消费端持久应用业务事件后才提交游标；同一回报可重复投递。首次从明确指定的保留起点读取；再连接从已保存游标之后读取。 |
| [AccountQueryService](../../proto/qmt/proxy/v1/accounts.proto) | 对已授权的账户分别读取资金、持仓、当日委托和当日成交。每次首读冻结该项终端观测。列表续页绑定调用方、账户、方法和同一观测；过期返回 `OUT_OF_RANGE`，整项重读。成功空列表有效，资金记录缺失则返回错误。四次读取各有其时点。 |
| [ReferenceDataService](../../proto/qmt/proxy/v1/reference.proto) | 按证券查基础资料，按交易所及日期区间查交易日。缺失日历资料返回错误，完整覆盖的休市区间返回空。SDK 可独立使用，WT 部署可用作基础资料核验。 |

### WT、Proxy 与 Agent 的字段转换

一次五分钟查询中，WT 适配器按本地合约资料将 `SZSE.000001` 映射为 `Instrument.stock_code = "000001.SZ"`，将 `KP_Minute5` 映射为 `BAR_PERIOD_MINUTE_5`。Proxy 校验后通过 SHM 转交同一完整代码及枚举语义。Agent 调用 `get_market_data_ex` 时直接把该代码放入证券列表，并将周期译为 `5m`。独立客户端可以从完整代码和 SDK 枚举开始调用。[迅投行情参数](https://dict.thinktrader.net/innerApi/data_function.html)

| 边界 | 负责的转换与校验 |
|---|---|
| WT 适配器 ↔ SDK | Parser、Trader、HistoryLoader 共用证券映射，按合约交易所双向转换市场标识，保留六位代码及前导零。历史适配器解释 WT 的周期、复权标记以及原始或最终 K 线请求。WT 的前后复权后缀只给出方向；须核定算法后才能选择普通或等比。由 WT 用因子加工时请求 RAW。其他客户端无需认识 WT 的代码后缀。[WT 代码解析](../../src/Share/CodeHelper.hpp) |
| Proxy ↔ SHM | 每个证券标识必须是六位 ASCII 数字，后接大写后缀 `.SH` 或 `.SZ`。协议枚举必须是已知业务值，缺省、格式错误或未知值返回 `INVALID_ARGUMENT`；合法组合未获配对支持返回 `FAILED_PRECONDITION`。按相同完整代码做订阅去重、分页绑定与命令内容核对。Proxy 负责身份、授权、去重和游标；两段协议分别编码，证券、周期和复权含义保持一致。 |
| Agent ↔ 迅投内置 Python | 在函数调用边界把类型转换一次。证券列表和 `passorder` 可直接使用完整代码；委托、持仓和成交对象分别返回代码与市场时，核实 `m_strInstrumentID`、`m_strExchangeID` 后组合。来源市场缺失或冲突时报告源数据错误，不按代码前缀猜市场。行情数量按入口和品种核定单位后换算成股或份；行情时间、券商日期时间按来源时区转为 UTC 毫秒，交易日另存。[迅投交易对象](https://dict.thinktrader.net/innerApi/data_structure.html) |

历史参数的完整对应见 [BarPeriod 与 Adjustment](../../proto/qmt/proxy/v1/history.proto)。枚举零值表示未指定；不复权必须显式传 `ADJUSTMENT_RAW`。Agent 依据枚举传入明确参数，避免采用终端主图默认值。交易日历按市场查询，`TradingDaysRequest.exchange` 仍传单独的 `SH` 或 `SZ`。[迅投交易日历](https://dict.thinktrader.net/dictionary/stock.html)

| 其他字段 | 来源与转换 |
|---|---|
| 买卖方向 | 下单的 SDK Side 经 Agent 映射到现货 `passorder` 的 opType（买 23、卖 24）；读取委托或成交时按股票 `m_nOffsetFlag`（买 48、卖 49）还原方向。其他源值不推断为买或卖。[现有下单入口](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/trading_kernel.py) · [委托核查](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/trading_contract.py) |
| 委托状态和编号 | Agent 保留 `m_nOrderStatus` 的原始整数，并映射到 SDK OrderStatus；新遇到的原码保留，归一化状态为 UNSPECIFIED。委托号 `m_strOrderSysID` 与成交号 `m_strTradeID` 保留来源字符串。Proxy 的命令阶段按 Journal 记录独立维护。 |
| 资金、持仓与报价 | 资金取 ACCOUNT 对象的各项金额，持仓分别取总量与可卖量。十进制定点金额沿用 SDK 精度约定；委托限价、成交均价与逐笔成交价分别保留。Tick 买卖盘按同侧价量配对，原始证券状态仅取当前入口有效的 `stockStatus`。缺失与显式零分别表达在可选字段中。[迅投数据结构](https://dict.thinktrader.net/innerApi/data_structure.html) |

**草案升级。** 旧 Instrument 的字段 1、2 和名称 exchange、code 已保留，新的完整代码使用字段 3；委托源状态整数也使用新字段号。依赖旧草案的客户端和服务须同时更新并重新生成存根；仅含旧字段的证券在新服务端按缺少完整代码拒绝。若需迁移旧订阅意图，使用其原有市场和六位代码显式组合后重新确认；未决写命令沿原命令身份核查，协议升级不触发重新下单。

### 新增只读契约的来源与 WT 映射

| 业务 | 迅投内置入口与字段口径 | WT 适配边界 |
|---|---|---|
| 账户对账 | `get_trade_detail_data` 分别读取 ACCOUNT、POSITION、ORDER、DEAL 终端缓存。绑定及交易日须从已核验的账户会话确定。仅交付授权账户的观测，不因空集或查询超时改变未决命令状态。[迅投查询语义](https://dict.thinktrader.net/innerApi/question_answer.html) | 对应 [ITraderApi 四查询及 SPI](../../src/Includes/ITraderApi.h)。适配器取齐同一观测所有页才交付一次回调；用于余额或可卖量控制的必需字段缺失则该项查询失败，保留未知；外部委托可无本系统命令关联。查询行与回报按账户、市场、交易日及券商业务编号关联，查询令牌和交易回报游标分别保存。 |
| 委托与成交 | 股票委托的限价、成交均价、委托日期时间、废单说明和单笔成交价分别取自源对象。来源无值时省略。仅有错误文本不能证明拒单。[迅投交易对象](https://dict.thinktrader.net/innerApi/data_structure.html) | [WTSOrderInfo](../../src/Includes/WTSTradeDef.hpp) 接收委托价、时间和状态说明；均价保留在 SDK，逐笔价进入 WTSTradeInfo。 |
| 盘口与状态 | 最新快照使用 `get_full_tick`，推送和历史快照分别核验源字段。买卖价量按档配对、折算成股或份，再去除源端空档占位。状态保留已知来源码。[迅投 Tick](https://dict.thinktrader.net/innerApi/data_structure.html) | [WTSTickStruct](../../src/Includes/WTSStruct.h) 最多接收买卖各十档，源端有效档从最优开始填。标准 Tick 没有证券状态位，SDK 可直接读取该字段。 |
| 五分钟与因子 | `get_market_data_ex` 使用基础周期 `5m`。单证券 `get_divid_factors` 返回各生效日的源系数。分页固定来源版本，时间窗口按上海生效日零时筛选。[迅投行情函数](https://dict.thinktrader.net/innerApi/data_function.html) | [实盘加载器](../../src/Includes/IDataReader.h) 和[回测加载器](../../src/WtBtCore/HisDataReplayer.h) 可请求 KP_Minute5。WT 用累计复权因子；启用映射前须核实源系数方向、起算基准和跨窗口累计，用已知除权日前后价格验算。全量加载按配置的证券范围分别获取。 |
| 证券资料与日历 | `get_instrument_detail`（旧版 `get_instrumentdetail`）支持最小价格变动等字段。合约乘数不能证明每手数量、下单步长或最低委托量。日历由终端内置 `get_trading_calendar` 读取，部署先核验节假日数据覆盖。[迅投行情函数](https://dict.thinktrader.net/innerApi/data_function.html) · [迅投日历说明](https://dict.thinktrader.net/freshman/rookie.html) | [ParserAdapter](../../src/WtCore/ParserAdapter.h) 的合约列表回调为空；品种和日历由 WT 基础资料流程消费，查询操作本身不改动引擎配置。 |

契约验收使用两只证券的不同深度盘口、缺失及已知空盘口、跨页时变化的账户缓存、可用余额为零和源字段缺失、同一委托的两笔成交、合法休市与缺日历、除权日前后及原生五分钟线样本。SDK 先校验配对能力，再按来源独立验证快照、推送和历史读取。以下为设计，实际券商实例的字段、单位及时间覆盖待只读验真。

**失败与恢复。** 字段无效、空的必选分支或缺少业务必填值返回 `INVALID_ARGUMENT`。v1 支持的业务组合若未在实例开放，返回 `FAILED_PRECONDITION`；账户权限不足返回 `PERMISSION_DENIED`。同一订阅版本配不同集合、乱序修订或跨查询误用令牌时拒绝处理。历史版本或已发游标超出保留范围返回 `OUT_OF_RANGE`：历史整次重读，行情显式报告缺口后重建基线，交易先对账并核定可接续的位置。源端发现无法补回的交易事件缺口时结束流并报告 `DATA_LOSS`。客户端只可在对账恢复完成后重新开放受影响的交易。首次只读保留范围不能证明账户历史完整。

业务截止约束实际 SDK 派发，gRPC deadline 约束调用方等待。返回 `DEADLINE_EXCEEDED`、`UNAVAILABLE` 或查询原命令暂时 `NOT_FOUND` 时，调用方保留原身份和未决记录。上述状态均不足以推断已拒单或重新下单。消息金额按各字段单位表达，委托与成交价使用十进制文本保存价格精度；枚举零值不构成买入、卖出或已成交。使用新编号追加字段，删除已发布字段时保留其名称与编号。

### SDK RPC 与迅投内置 Python 逐项对照

以下是 v1 的接口设计。表中 `C` 表示 QMT 策略进程中的 `ContextInfo`。第一列给出 gRPC 请求、响应类型，`stream` 表示服务端流。中间两列用于实现 Agent，末列标出由 Proxy 提供的行为。字段可用性以目标终端、账号权限和配对能力为准。

#### 实时行情 · MarketDataService

全推订阅允许传市场或证券列表，返回整数订阅号。回调只提供发生变化的证券。瞬时快照、源订阅与退订的函数签名见[迅投行情函数](https://dict.thinktrader.net/innerApi/data_function.html)，源字段见[迅投 Tick 结构](https://dict.thinktrader.net/innerApi/data_structure.html)。

| RPC · 请求 → 响应 | 迅投函数与入参 | 源返回 → SDK 字段 | Proxy 自有能力 |
|---|---|---|---|
| `GetSnapshot` · `GetSnapshotRequest → SnapshotResult` | `C.get_full_tick(stock_code=代码列表)`，列表取自请求的 instruments，每项取 stock_code。 | 按证券代码索引的字典 → ticks；每只证券用自己的行情时间。Tick 字段映射见下文。 | 汇总本次成功读取中暂无值的证券为 unavailable；源调用失败时返回错误。 |
| `SetSubscription` · `SetSubscriptionRequest → Subscription` | 请求带 subscription 和完整 instruments。按共享需求的差量，必要时由 Agent 调用 `C.subscribe_whole_quote(code_list, callback)` 或释放旧源订阅。 | 新建源订阅取得的整数 subId 由 Agent 持有；RPC 返回已生效的逻辑句柄 client_id、subscription_id、revision。 | 校验凭据与归属，幂等替换集合，在多个客户端间复用源订阅。逻辑 UUID 由 SDK 生成。 |
| `WatchTicks` · `WatchTicksRequest → stream QuoteFrame` | 客户端提供 subscription、after_cursor。新建基线取 `C.get_full_tick`；增量来自已有全推 callback。QMT 回调按来源会话接收。 | 基线字典或回调的证券与报价 → TickBatch.ticks；新基线末片列明 unavailable。 | 按客户端过滤，协调快照与增量，生成 kind、cursor、snapshot_complete 和 heartbeat；续读、重放或报告缺口。 |
| `CloseSubscription` · `Subscription → google.protobuf.Empty` | 依据句柄关闭当前逻辑订阅。最后一份共享需求释放时，Agent 以同一源会话的整数编号调用 `C.unsubscribe_quote(subId)`。 | QMT 退订不产生对外业务对象；逻辑关闭成功返回 Empty。 | 校验归属和 revision，幂等关闭指定版本；其他客户端仍使用的源句柄保留。 |

**Tick 字段。** 字典键 → instrument.stock_code；源行情时间 time 或经该入口核实的时间标签 → time_ms；交易日按源时间和沪深交易日历核定。lastPrice、open、high、low、lastClose → last、open、high、low、previous_close；日内累计 volume、amount → volume、amount。bidPrice/bidVol 与 askPrice/askVol 分侧按档配对为 bids/asks 的 price、quantity。有效的 stockStatus → source_stock_status。Agent 按入口核实数量单位再换算；历史快照、实时快照及回调分别验证可用字段。

#### 历史数据 · HistoryService

下列读取均按单证券执行。`get_market_data_ex` 的 stock_code 传单元素列表，fields 取所需源字段，start_time、end_time 取转换后的市场时间，count 按源读取窗口选取；显式传 subscribe=False、fill_data=False。SDK 的 page_size、page_token 用于 Proxy 分页。当前已有分钟 Agent 读取未复权一分钟线，其他组合按配对验收。[迅投历史函数](https://dict.thinktrader.net/innerApi/data_function.html) · [现有分钟读取](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/history_1m.py)

| RPC · 请求 → 响应 | 迅投函数与入参 | 源返回 → SDK 字段 | Proxy 自有能力 |
|---|---|---|---|
| `QueryBars` · `QueryBarsRequest → BarPage` | `C.get_market_data_ex`；query 提供证券和窗口，period 传 1m、5m 或 1d，adjustment 映射到对应 dividend_type。 | 证券对应的数据表 → bars；源时间按已核实的周期边界换算为 start_ms、trading_day，open/high/low/close、volume、amount 对应各自字段。只交付已闭合 K 线。 | 默认只读；首请求显式允许下载时按下文处理缺口，随后固定来源与复权基准，裁剪到左闭右开区间并生成各页 info。 |
| `QueryTicks` · `QueryTicksRequest → TickPage` | `C.get_market_data_ex`；同一 query 窗口，period=tick、dividend_type=none。 | 本地历史快照记录 → ticks，采用上述 Tick 字段；保留同一毫秒内的源顺序。 | 固定版本并按准确记录位置续页，同毫秒跨页时仍可区分记录。 |
| `QueryAdjustmentFactors` · `HistoryQuery → AdjustmentFactorPage` | `C.get_divid_factors(stock_code)`，传单个完整证券代码；按请求窗口筛选返回的生效日。 | 字典的日期键 → effective_day；该日返回序列的复权系数 → source_factor。保留迅投事件系数口径。 | 排序、区间裁剪、固定版本及分页；写入 info 的 source_version、scanned、gaps、next_page_token 与其他历史页相同。 |

#### QueryBars 的只读与按需补数

WT 外部加载器读取 K 线只调用 `QueryBars`。首次请求可设置 `QueryBarsRequest.allow_download_if_missing`，省略或传 false 均只读 QMT 本地行情库，传 true 表示允许 Proxy 在已确认缺口时协调 Agent 补数。独立 SDK 客户端使用相同契约。SDK 和加载器均无需调用准备或进度 RPC。下载写入 QMT 终端管理的行情缓存，与交易写入权限相互独立。迅投下载函数返回 None，覆盖情况以回读结果为准。[迅投内置下载与读取函数](https://dict.thinktrader.net/innerApi/data_function.html)

| 首次查询的情况 | Proxy 行为与结果 |
|---|---|
| 只读 | 从已配对来源读取。成功时按现有规则返回 bars、scanned、gaps 和续页令牌；即使存在缺口也不派发下载。 |
| 已允许补数，目标区间覆盖完整或已确认全程休市 | 直接返回原读取结果。判定依据是证券、基础周期、区间及可核实的交易日历和源覆盖；行数少或空结果本身不能证明缺数据。 |
| 已允许补数，目标区间存在已确认的历史缺口 | Proxy 校验当前主体的行情补数权限和配对的证券、基础周期及区间能力。仅在需要派发时检查下载授权；未授权返回 PERMISSION_DENIED，配对未提供所需能力返回 FAILED_PRECONDITION。Agent 在 QMT 内调用 `download_history_data(stockcode, period, startTime, endTime)` 准备所缺的基础周期。 |
| 下载函数已返回 | Proxy 按原证券、周期、时间窗口及复权方式重新发起本地读取，用回读结果建立版本和分页。仍有已确认缺口时照实返回 gaps，外部加载器只向 WT 交付完整所需窗口；来源不可达或覆盖无法判定时报告错误，不根据空页猜测休市或反复下载。 |

**分页与并发。** 允许补数时，Proxy 在第一页发出前判定整个请求窗口的覆盖并完成必要回读。续页固定同一来源版本和查询参数（含下载开关），只读原版本；变更开关须从新查询开始。相同授权来源、证券、基础周期及缺口的并发请求复用已在途的准备，完成后各自按原复权口径取数。整个调用沿同一 deadline，超时不代表原下载未执行；重试先查本地覆盖和原在途任务，再决定是否需要派发。当前已有 SHM 补齐合同列出 1m、1d；5m 的读取与下载能力须分别配对，不能从可读推断可下载。[已有补齐能力合同](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/history_preparation.py)

**WT 缓存边界。** 开关仅对实际进入 Proxy 的 QueryBars 生效。原生 Reader 或回放器命中已缓存的序列时，可能返回比策略请求更少的 K 线并跳过外部加载器。本契约不改变该行为。[实盘缓存读取](../../src/WtDataStorage/WtDataReader.cpp) · [回测切片](../../src/WtBtCore/HisDataReplayer.cpp)

**验收。** 省略开关和显式 false 在有缺口时均应产生零次下载；true 且已有完整覆盖或合法休市时也应为零次。用替身制造已证实的缺口，核对相同缺口并发只派发一次、回读仍有缺口时如实返回、续页不派发下载；覆盖不足且无权限、能力不可用、源错误及派发后超时分别校验。

#### 账户查询 · AccountQueryService

绑定解析出已授权的 accountID、accountType。Agent 在以下四次独立读取中使用全局 `get_trade_detail_data(accountID, accountType, 数据类型)`，按账户读终端缓存，省略策略过滤参数。每次结果保留自身的 AccountObservation：binding_id、来源标识 source_id、核实的 trading_day、Agent 观测时刻 observed_at_ms。后三个列表请求的 page_size、page_token 由 Proxy 处理。[迅投交易查询](https://dict.thinktrader.net/innerApi/trading_function.html) · [账户缓存语义](https://dict.thinktrader.net/innerApi/question_answer.html) · [交易对象字段](https://dict.thinktrader.net/innerApi/data_structure.html)

| RPC · 请求 → 响应 | 迅投函数与入参 | 源返回 → SDK 字段 | Proxy 自有能力 |
|---|---|---|---|
| `GetAccount` · `AccountRequest → AccountBalance` | binding_id → 绑定账户，查询类型 ACCOUNT。 | 核实账户及币种后，m_dBalance、m_dAvailable、m_dFrozenCash、m_dInstrumentValue → total_assets、available_cash、frozen_cash、market_value。 | 附 observation 和 currency_source。QMT 明报人民币时以终端为准；字段为空字符串或缺失时仅接受同一账号、环境的私有 account_binding（CNY、cny_cash_shsz_v1）。外币、未知代码及非法类型一律拒绝。可选金额区分缺失与零。 |
| `ListPositions` · `AccountListRequest → PositionPage` | 同一查询函数，类型 POSITION。 | 持仓对象 → positions。市场与代码 → instrument；m_nVolume、m_nCanUseVolume、m_nYesterdayVolume、m_nFrozenVolume → quantity、sellable_quantity、yesterday_quantity、frozen_quantity。 | 固定首次观测后分页，info 含 observation、next_page_token。 |
| `ListOrders` · `AccountListRequest → OrderPage` | 同一查询函数，类型 ORDER，读取当前交易日委托。 | 委托对象 → orders，即下文的 OrderUpdate 字段。可返回本系统之外的账户委托。 | 按同一当日观测分页，供重启与回报缺口对账。 |
| `ListFills` · `AccountListRequest → FillPage` | 同一查询函数，类型 DEAL，读取当前交易日成交。 | 成交对象 → fills，即下文的 Fill 字段；一次委托可有多笔成交。 | 按同一当日观测分页，保留各笔成交身份供对账。 |

**委托与成交共用的字段映射。** 查询行和推送事件使用同一协议类型。两者均由 m_strExchangeID、m_strInstrumentID 组成 instrument，从 m_nOffsetFlag 取得现货 side，由 m_strOrderSysID 取得 broker_order_id。

| 消息 | 迅投字段 → SDK 字段 |
|---|---|
| OrderUpdate | m_nOrderStatus → source_order_status 和归一化 status；m_nVolumeTotalOriginal、m_nVolumeTraded → ordered_quantity、filled_quantity；m_dLimitPrice、股票 m_dTradedPrice → limit_price、average_fill_price；m_strInsertDate 与 m_strInsertTime → created_at_ms；有效的 m_strErrorMsg 或 m_strCancelInfo → status_message。 |
| Fill | m_strTradeID → execution_id；m_nVolume、m_dPrice → 本笔 quantity、price；m_strTradeDate 与 m_strTradeTime → executed_at_ms。按账户、市场、交易日及 execution_id 核对单笔事实。 |

#### 交易命令与回报 · OrderService、TradeReportService

写命令须通过账户授权和配对能力校验。下表描述字段流向；命令状态取自 Proxy Journal，委托状态与成交事实取自 QMT。[迅投交易函数](https://dict.thinktrader.net/innerApi/trading_function.html) · [迅投主推回调](https://dict.thinktrader.net/innerApi/callback_function.html) · [当前 Agent 的调参顺序](../../connectors/qmt_shm/agent/guanheng_qmt_shm_agent/trading_kernel.py)

| RPC · 请求 → 响应 | 迅投函数与入参 | 源返回 → SDK 字段 | Proxy 自有能力 |
|---|---|---|---|
| `PlaceLimitOrder` · `PlaceLimitOrderRequest → CommandReceipt` | `passorder(opType, orderType, accountID, orderCode, prType, modelPrice, volume, strategyName, quickTrade, userOrderId, C)`。现货按 side 选 23/24；orderType=1101、prType=11；orderCode、modelPrice、volume 取完整证券代码、限价、股数或份额；账号与策略名取绑定；当前 Agent 使用 quickTrade=2 和已保存的源关联标识 userOrderId。 | 迅投未定义可据以确认委托成功的业务返回值；后续通过 m_strRemark 核实关联，再从委托或成交对象取券商编号。 | key 下持久去重，保留 client_order_id 及可选 client_tag，派发前检查 expires_at_ms。收据的 key、phase、reason_code、updated_at_ms 反映命令阶段。 |
| `CancelOrder` · `CancelOrderRequest → CommandReceipt` | `cancel(orderId, accountId, accountType, C)`；orderId 取已核实的 broker_order_id，账户与类型取绑定。 | 实际布尔返回 → 可选 cancel_signal_sent，仅说明是否发出撤单信号。最终撤单状态取委托回报或查询。 | 用本次 key 去重，以 original_command_id 和券商号核对原单，检查 expires_at_ms，独立保存撤单收据。 |
| `GetCommand` · `CommandKey → CommandReceipt` | **Proxy 自有 RPC**。按 binding_id、command_id 查询 Journal，此读取不调用 QMT。 | 返回原命令最近有证据的收据；已有撤单布尔结果时一并返回。terminal_order_observed 表示完整账户委托查询已核实关联原单终态，独立于原 SDK 调用阶段。 | 权限校验、持久核查、保留结果未知状态。读取收据不会重发命令。 |
| `WatchTradeReports` · `WatchTradeReportsRequest → stream TradeFrame` | 初始化以 `C.set_account` 绑定账户。源端 `order_callback(C, orderInfo)`、`deal_callback(C, dealInfo)`、`orderError_callback(C, orderArgs, errMsg)` 由终端触发。客户端的 binding_id 与 after_cursor 或 initial 交给 Proxy。 | 回调对象 → TradeEvent.order 或 fill，字段同上。明确归属的拒绝 → rejection.operation、reason_code，可附已核实的 broker_order_id、source_code、脱敏 source_message；下单异常回调本身不能证明撤单失败。 | Journal 按账户排序，按起点重放并接续推送；生成 cursor 与 heartbeat。保留 trading_day、可选 source_time_ms；有证据才关联 command_id、client_order_id。 |

#### 证券资料与日历 · ReferenceDataService

资料从终端内置行情接口取得，交易日历依赖目标终端已下载并具有相应日期覆盖的资料。[迅投合约资料](https://dict.thinktrader.net/innerApi/data_function.html) · [内置交易日历](https://dict.thinktrader.net/dictionary/stock.html)

| RPC · 请求 → 响应 | 迅投函数与入参 | 源返回 → SDK 字段 | Proxy 自有能力 |
|---|---|---|---|
| `GetInstrument` · `Instrument → InstrumentDetails` | `C.get_instrument_detail(stock_code)`；旧版配对使用 `C.get_instrumentdetail(stock_code)`。 | 合约字典的 ExchangeID、InstrumentID → instrument；InstrumentName、PriceTick、OpenDate、IsTrading、ProductType → name、price_tick、listing_day、is_trading、source_product_type。特殊上市日期与未知类型按字段契约省略。 | 校验请求与来源证券一致，按配对投影可用字段。 |
| `GetTradingDays` · `TradingDaysRequest → TradingDays` | 全局 `get_trading_calendar(market, start_time, end_time)`；exchange → market，first_day、last_day → 含两端的 YYYYMMDD 字符串。 | 交易日字符串列表 → days（YYYYMMDD 整数，按升序去重）。 | 核对区间覆盖；可确认全部休市时返回空列表，缺少日历覆盖时报告错误。 |

## 两段通信协议

本地通道能证明请求尚未发往 Agent 时，Proxy 把下单或撤单的阶段记为“确定未调用”。例如未能入队、排队期间成功取消或旧连接关闭时仍留在队列。进入派发后发生的通信中断或超时继续沿原命令身份核查。

QMT Proxy SDK 调用已配置的本机或内网 gRPC 端点。Proxy 向客户端发布当前实例经配对核验的能力、来源和就绪状态。Proxy 面向 Agent 的执行协议在已认证的 SHM 会话上交换能力请求、结果、回报与确认。Agent 只接受已授权的操作，在 QMT 原策略线程调用 SDK；异步 SDK 回调只复制事件，由通信侧按序发送。两段协议各自版本化，Proxy 显式映射操作与错误。跨进程传值，框架对象、券商 SDK 对象和本地指针均由各自进程持有。

| 业务 | 客户端 SDK ↔ Proxy 业务接口 | Proxy ↔ Agent 执行接口与返回 |
|---|---|---|
| 行情快照与订阅 | 客户端可查询指定证券的快照。订阅按消费者提交期望证券集合和修订号。SetSubscription 返回逻辑订阅句柄。WatchTicks 在快照批次中交付游标，并在最后一片列出暂无报价的证券；客户端随后按游标续读。 | Proxy 合并当前消费者的需求，向 Agent 申请配对能力内的源订阅。Agent 可按板块订阅并过滤证券，返回有效范围、初始快照、带会话和序号的后续行情以及缺口。一个消费者退订只释放自己的需求。 |
| 历史读取与补齐 | 调用方指定证券、周期、时间窗口、复权口径读取 K 线或因子。Proxy 返回数据、实际覆盖、来源版本和续页位置。K 线查询可显式允许 Proxy 对已确认缺口补数并重读；外部加载器只调用 QueryBars。 | Agent 按能力在策略线程调用分钟、日线或因子接口，分段返回结构化数据。Proxy 内部准备任务通过 Agent 调用已配对的终端下载能力。Proxy 按同一来源和查询条件组合分页，暴露缺口或源错误。 |
| 账户查询 | 客户端独立查询资金、持仓、委托和成交。成功空集是有效结果。返回绑定身份、交易日、来源及观测时间。 | Agent 按绑定账户执行对应查询。Proxy 校验字段、币种和来源；四次独立观测各保留自己的时间。 |
| 下单、撤单和命令核查 | 客户端按原命令 ID 提交或查状态。提交回执、明确拒绝、结果未知和券商订单状态分别表达；撤单另有命令 ID，并引用原单。 | Proxy 先持久记录再派发。Agent 核对绑定、写权限和截止时间后调用 SDK，报告已知执行阶段。Proxy 对重复 ID 核对请求内容，相同内容返回原记录，内容冲突则拒绝。 |
| 交易回报 | 客户端按账户及游标取委托、成交、拒单回报，消费端持久处理后推进自己的位置。 | Agent 将券商回调附来源会话、绑定和序号送出。Proxy 持久化后才向源确认，独立向客户端提供重放。Proxy 已接收与消费者已处理分别记录。 |
| 证券资料和分析 | 外部只读消费者按已声明的能力查询证券范围、资料及分析数据。Loader 按需使用历史数据和因子。 | Agent 读取证券资料和分析数据，Proxy 按实例的配对能力提供对应操作。 |

表中描述业务操作，其名称和字段语义用于设计评审。实现时应给每项操作登记请求、成功/空/失败响应与版本，用同一组脱敏样本验证 SDK、Proxy 和 Agent。配对声明支持的协议版本及操作。能力不匹配时，Proxy 返回对应的能力错误。

## 三端的状态归属与恢复

- **行情。** 每个客户端持有自己的期望证券集合，Proxy 拥有活动订阅与游标，Agent 拥有实际 SDK 订阅句柄。客户端重连先沿原订阅和游标续读；原订阅已回收时，使用新 UUID 重送期望集合。队列溢出或游标过期时报告缺口并从新快照继续，缺失的增量不得标作连续回放。快照模式和推送模式分别声明。流上通过心跳报告空闲，断流后按已处理游标重新订阅。
- **历史。** 原生实盘加载器没有起止时间参数，由实例历史窗口提供范围。分页固定证券、时间边界、周期、复权口径和来源版本；中途变化则整批作废。后端核对时区、交易日、成交量和金额单位，区别休市与缺页。完整结果交给 Reader；写入正式历史文件沿已有发布流程。回测可通过独立的 `IBtDataLoader` 或已保存的 WT 文件进入 [HisDataReplayer](../../src/WtBtCore/HisDataReplayer.cpp)，复用相同数据口径；历史 Tick 须声明独立能力。行情回调不触发历史下载。
- **交易。** 调用方保有策略归属、风控、委托关联和消费位置；Proxy 独占通信 Journal；券商委托与成交事实来自 QMT。跨端保留原命令 ID、调用方委托号、券商委托号和成交号之间的关联。提交后失联时，Proxy 依原记录核查，调用方可继续读账户；已进入 SDK 而无法证明结果的命令保持未知。重启后先重放、查询和对账，按券商业务身份消除查询与回报交界处的重复，再恢复受影响的写入。回报无法完整恢复时显式报告缺口。
- **生命周期。** 端口监听、SHM 握手、具体业务就绪和交易授权分别上报。请求的剩余时间贯穿两跳；大批历史分页给行情心跳和交易回报保留调度机会。停止时先关闭业务准入，再排空回调并记录未决状态。超时不会撤销已发生的 SDK 调用。

以撤单为例，调用方用撤单 ID 和原券商委托号向 Proxy 提交。Proxy 持久记录命令后经 SHM 发给 Agent。若 Agent 已调用 SDK 而客户端的 RPC 超时，调用方以同一撤单 ID 查询。即使收到 SDK 已返回的记录，该笔委托最终为已撤、部分成交后撤或全部成交，仍按后续券商回报和查询核定。

## WT 和 wtpy 的启动入口

| 运行入口 | 数据流与生效配置 |
|---|---|
| 直接接收 Tick | WT 的 ParserAdapter 按 `module: ParserQmtProxy` 加载 DLL。插件维护每只证券当日的累计成交量与金额，向 WT 交付累计量及相邻观测的增量。初始快照、游标失效后重建的快照和跨日首条行情均建立新基线，当笔增量记零。携带连续游标的重连保留上一笔基线。 |
| 实时 CTA 分钟主线 | QuoteFactory 加载 ParserQmtProxy，用 WtDataStorageLifecycle 把 Tick 汇入本地分钟块，写好后经本机 UDP 转发。CTA 配置 ParserUDP，Reader 指向同一个目录；分钟结束后由 WT 触发主 K 线闭合及策略重算。每个存储目录由一个 QuoteFactory 写入。[分钟行情部署](../../strategies/strategy_v1_wtpy/README.md#分钟主-k-线的行情写入者) |
| 标准交易插件 | `module: TraderQmtProxy` 在标准 TraderAdapter 注册 SPI 并完成资金、持仓、委托和成交基线。WT 通道就绪和允许新写命令是两种状态。写入还要求显式授权、当日基线完整、原未决命令已核对，并收到 Proxy 已追平的回报心跳。 |
| 断线、挂单归属与日切 | 重连时逐条处理已保存游标后的回报。补齐挂单的本地归属时重新查询并替换 WT 基线；新交易日重新核验账户、重建持仓和挂单，重新取得追平证明后才能派发。QMT 昨夜持仓保留上一日快照含义；WT 现金持仓按当前总量与可卖量投影。 |
| gRPC 长流 | 普通调用使用 `proxy.timeout_ms`。行情或交易回报流每收到一帧或心跳，重置 `proxy.stream_idle_timeout_ms` 的无进展计时；缺省为普通超时与 15 秒两者中的较大值。自定义服务端心跳时应相应配置无进展期限。 |

### 观衡公开监控

可选公开状态由 Proxy 和 wtpy 只读启动器分别发布。每个服务拥有自己的稳定实例身份和每次启动的运行代。观衡消费现有 CURRENT、状态快照和实例清单，在两次页面刷新仍未取得新发布时将活动状态标为无法核实。QMT 源握手、Proxy 回报采集及 WT 通道就绪各自取自相应运行组件，观察失败不会影响共享内存、策略和交易。发布协议与页面字段见[观衡读侧](../modules/observer-platform.md#qmt-proxy-与-wtpy-只读通道)。

### wtpy 研究回测归档

wtpy 回测完成后以独立运行目录发布版本化回执。v2 的公共发布器接受策略身份、展示名称、初始本金、决策和预热窗口、实际加载的 Porter 摘要、行情接入接口、行情源种类、输入快照、费用配置摘要、复权口径和策略参数。资金与成交是必需原生表，持仓、信号、平仓明细及逐日公开决策按实际提供情况列入文件清单。已提供的空表记零行，缺项表示未提供。读侧校验摘要与行数后按报告元数据展示策略，不按策略名称选择解析器。支持阅读既有归档，版本升级不重写历史结果。

观衡读取这些原件展示资金曲线与逐笔模拟成交。每日权益为初始本金加原生 `dynbalance`，该列已扣除手续费。证券、时间、方向、开平、成交价、数量和费用来自逐笔原件，保留原顺序。缺少原件或摘要不符时不给出有效绩效。历史读取通道与行情真实性分别标识；研究结果的范围限定为这次模拟运行。

八 ETF 的日期回测由 `Backtest.cmd` 启动。回放区间按上海日期含首尾，策略在日线收盘回调中通过 WT 的 `stra_get_bars` 读取截至当日的未复权和等比前复权历史。预热行情可以早于起始日；账户从本次回放的初始本金和空仓开始，全部委托、成交及费用由 WT CTA 回测引擎模拟。申赎及其他无历史来源的辅助指标沿用策略缺失语义。回测完成后以原生资金和成交文件发布归档。已有冻结输入走独立的归档重放入口。

### 实盘和回测历史加载器

两个 Runner 各自实现 WT 的加载器，复用同一个 C++ `PorterHistory`。策略沿用 `stra_get_bars`。缺省历史配置或显式选择 `native` 时走 WT 原路径；选择 `qmt_proxy` 时使用当前实例的 SDK 凭据、预热时间窗和证券范围，同时注册 Python 历史回调会阻止该实例启动。[历史后端](../../src/QmtAdapters/history/PorterHistory.cpp)

#### 实盘 WtPorter.dll

`data.history_loader.source=qmt_proxy` 时，WtRtRunner 把自身注册为 `IHisDataLoader`。默认的存储 Reader 或显式 `WtDataStorage` 由同目录的 `ReaderQmtHistory` 接管，也可显式填写该模块名。指定其他 Reader 或加载失败会阻止该实例启动。Reader 共用 WT 的本地实时块，在加载器返回的整窗内先按本次查询截至分钟裁剪，再取末尾所需根数。同日日线在交易时段收盘后可见。历史与实时段重合时按闭合时间衔接。缓存不足仍可能少于策略请求的根数。[宿主接线](../../src/WtPorter/WtRtRunner.cpp) · [Reader 实现](../../src/WtDataStorage/WtDataReader.cpp)

#### 回测 WtBtPorter.dll

`replayer.history_loader.source=qmt_proxy` 时，WtBtRunner 向 HisDataReplayer 注册 `IBtDataLoader`。读取日线和分钟线时，即使在回放途中首次请求另一只证券，也只交付模拟时钟已经闭合的前缀；前缀为空返回零根。开启真实 Tick 回放时，`QueryTicks` 读取指定交易日：成功空集允许沿原生规则用 K 线模拟，来源失败则中止该次回放，不能生成正常完成回执。成功返回的末笔 Tick 也须交付。使用 `set_time_range` 覆盖时间时，生效区间仍须由配置窗口覆盖。[回测宿主](../../src/WtBtPorter/WtBtRunner.cpp) · [回放切片和来源选择](../../src/WtBtCore/HisDataReplayer.cpp)

#### 两个 DLL 共用的部分

原始和最终 K 线都走 `QueryBars`。缺省只读；允许下载时由 Proxy 编排缺口检查、补齐和重读。因子经 `QueryAdjustmentFactors` 读取，WT 回调在本次读取线程同步交付。Windows 的 QMT 构建入口位于适配器目录，保留原生 Porter 导出。运行时装配、DLL 复制位置及独立替身探针见[操作手册](../runbooks/qmt-proxy-wtpy.md)和[构建清单](../../src/QmtAdapters/CMakeLists.txt)。

## 实施顺序与验收

| 顺序 | 可运行的交付 | 验收依据 |
|---|---|---|
| 1a | 独立 SDK 程序 → 已配对 Proxy → 替身 Agent | 在没有 WT 源码、头文件、DLL 和 wtpy 的干净环境中，安装客户端制品，连接独立启动的 Proxy，查询能力、取得快照及一页历史，校验字段和单位。退出客户端后，另一消费者仍能读数。 |
| 1b | WT 标准启动 → gRPC Proxy → SHM → 替身 Agent → 快照／订阅 → WT 回调 | 对照两跳协议样本；用两个消费者验证独立增退订、初始快照、增量、游标过期和重连；验证原配置。 |
| 2 | 历史读取、补齐和因子 → 实盘 Reader／回放加载器 | 固定跨页数据核对 K 线数量、日期、单位、缺页、复权口径；分别用独立回测程序和 WT 核对同一份历史输入，断开 Proxy 后用各自的撮合模型重复回放。增加 wtpy 回测宿主注册用例，核对动态读取时只交付模拟时刻以前已闭合的 K 线、窗口不足时的返回和按交易日读取历史 Tick；保留纯本地回放用例。对照原资料与分析消费者。 |
| 3 | 账户四查询 → 模拟写入 → 回报消费及重启恢复 | 注入受理后丢回复、重复回报、事件缺口、调用方或 Proxy 重启和撤单结果未知；核对 SDK 调用次数、原委托关联、游标与查询结果。独立客户端与 WT 分别核验同一组模拟回报。只读实例的写调用数为零；验证身份不符的调用被拒绝。 |
| 4 | Windows 双进程、实际命名 SHM、旧配对兼容与迁移 | 用替身 SDK 验证真实传输。新增能力使用新配对实例及独立输出目录；再另行核验真实终端只读入口。 |

按实例切换，先行情和历史，再交易查询。切回时停止新消费者、排空回调并保留原配对、Journal 和数据版本；有未决命令时先沿原身份核查，避免两个执行者同时对同一账户发单。旧入口在依赖它的调用方迁完且重启恢复验收通过后再退出。Windows 端到端验收按操作手册记录实际来源、DLL 和回放输出。

## 当前分支的离线实现

两个插件、历史加载器及替身探针已具备以下本地接口。探针在工厂返回后调用 `bind` 和 `pump`，验证范围限于 WT 侧。

| 编号 | WT 接缝 | 本阶段契约 |
|---|---|---|
| QMT-CPP-01 | WT-D01，`IParserApi / IParserSpi` | 接收 WT 合约列表 `交易所.代码`，每次推进最多取一条行情；只投递已订阅的全量累计 Tick，区分空闲和断开。 |
| QMT-CPP-02 | WT-D05/D11，`IHisDataLoader` | 区分原始和最终 K 线，返回完整的一批数据，由 WT 切片。空批、无效或未覆盖由后端报告不可用。复权因子缺失时返回失败。 |
| QMT-CPP-03 | WT-T01/T02，`ITraderApi / ITraderSpi` | 连接登录后提供资金、持仓、委托和成交查询；默认拒绝写入。模拟测试可显式开放委托和撤单，结果从独立事件通道投递。 |
| QMT-CPP-04 | WT-O07，受管生命周期 | 每个适配器绑定构造线程；宿主在同一线程组装、调用、推进、释放。后端调用有界且不回调 WT。对象和视图的交接遵守原 WT 约定。注销和断开切断旧会话的回报派送，原委托事实仍归后端。 |

数据模型使用 WT 原生结构。行情后端负责标准化交易所、证券、时间和累计量；历史后端负责覆盖范围、复权口径和历史版本；交易后端负责账户授权、委托身份、去重和未知结果核查。本节离线构建仅绑定测试后端；生产构建的 gRPC 接入使用独立的实例配置。后端未提供的数据视为不可用。

行情与交易的实时推进各消费一条，队列和超时归后端。查询与历史读取同步返回，WT 回调在调用线程上可重入查询；回调期间不持锁。正式宿主的断线恢复与写入资格由独立 mTLS 替身验证。独立探针覆盖本机动态加载插件和 Reader 替身。生产回测宿主在 WtBtPorter 启动配置中注册 C++ 历史后端。

先运行替身探针，分别核对订阅过滤、有效和缺失历史、资金持仓委托成交查询、模拟写入与回报，以及断开和非属主线程拒绝。标准宿主已在 macOS 和 Windows x64 用替身验证断线、挂单归属恢复和交易日切换。真实终端的恢复行为仍待复验。

### 替身探针的插件装配和宿主注册

`src/QmtAdapters` 下的 `parser/`、`trader/` 和 `history/` 各维护自己的 WT 接口，`common/` 保存跨适配器共用的类型。正式插件通过 [Proxy](../../src/QmtAdapters/proxy) 连接 [QMT Agent](../../src/QmtAdapters/agent)，两端复用已配对的共享内存协议。

| 源码 | 产物 | 宿主入口 |
|---|---|---|
| `parser/Parser.h` / `parser/Parser.cpp` | Windows `ParserQMT.dll`，Unix `libParserQMT.so` | `createParser` / `deleteParser`，创建后用 `bindQmtParserBackend` 注入行情后端，由 `pumpQmtParser` 在属主线程推进。 |
| `trader/Trader.h` / `trader/Trader.cpp` | Windows `TraderQMT.dll`，Unix `libTraderQMT.so` | `createTrader` / `deleteTrader`，创建后用 `bindQmtTraderBackend` 注入交易后端并明确写入权限，由 `pumpQmtTrader` 在属主线程推进。 |
| `history/HistoryLoader.h` / `history/HistoryLoader.cpp` | `QmtHistoryLoader` 静态库 | 由宿主链接和创建，沿原生 `WtDtMgr::regsiter_loader` 注册给 `IDataReader`。 |

创建行情和交易插件对象后，宿主在初始化前绑定一次后端。未绑定时两种插件的 `init()` 拒绝启动。探针通过动态库实际调用上述入口，并在卸载前由原 DLL 删除对象。插件和宿主应使用同一套 WT 头文件、C++ ABI 和运行库。后端归宿主，寿命覆盖插件对象。正式宿主要先排空回调并释放 WT 缓存仍持有的插件行情对象，才能退出属主线程并卸载库。本独立构建的插件留在离线目录。

下面演示独立宿主直接注册加载器的方式。上文两个 Porter 已由各自的 Runner 承担加载器职责，正式接线在 Runner 内转发。

```cpp
guanheng::qmt::HistoryLoader history(history_backend);
data_mgr.regsiter_loader(&history);
data_mgr.init(data_config, engine);
```

`data.store.module` 继续选择原生 Reader，例如 `WtDataStorage`。历史加载器及其后端须存活到 Reader 停止使用它为止。探针通过 `IDataReader::init` 向 Reader 替身注册加载器，再从 Reader 发起历史查询。

### 独立构建与验证

在仓库根目录执行。将 `BOOST_ROOT` 替换为按 `config/native-dependencies.json` 核验并解包的 Boost 根目录。验证目标使用实际 WT 头文件和结构，后端替身仅编译进测试程序。

```text
cmake -S cmake/native/qmt_cpp_adapters -B <新构建目录> -DQMT_BOOST_ROOT=<BOOST_ROOT>
cmake --build <新构建目录> --config Release
ctest --test-dir <新构建目录> -C Release --output-on-failure
```

使用 Apple Silicon 时，当前 WT 原生对象池头文件依赖 x86 自旋指令，验证构建需使用 x86_64 和 Rosetta。给 CMake 配置追加 `-DCMAKE_OSX_ARCHITECTURES=x86_64`。Windows 目标为 x64，需在对应工具链另验。

## Windows 本机管理器

每份管理器在程序目录的 `manager-data/instances.sqlite3` 维护一个默认配对。首次启动进入初始化，可手动填写、导入部署配置或核验并沿用已有配对。唯一有效的旧登记自动迁移；多个有效旧登记由用户选择一次。已选配对丢失或被替换时进入恢复向导。保存配对后向导提供 Agent 安装与当前连接验证。可以稍后继续。以后打开直接进入运行状态。配对仍绑定 Windows 登录用户 SID，共享内存属于当前交互会话。

部署配置记录配对目录、QMT 根目录、模型名、配套解释器、许可证路径、网络参数及可编辑能力。可移植 JSON 只导出明确列出的部署字段，省略账号、密钥、证书、交易日志和运行读写模式。导入先展示差异；账号由操作者核对。网络变更沿用网络设置；模型和采集路径可单独保存。修改配对目录或冻结的账户与能力须生成并核验新配对，在原服务停止后切换默认登记并安装匹配 Agent，失败保留原配对。客户端使用新配对的凭据。

账户配对在生成时绑定券商账户及其环境（实盘或仿真）；有资金绑定时必须匹配同一账号和环境。管理器按配对显示环境，行情专用实例显示未绑定账户。QMT 终端登录和模型运行由操作者选择相应环境。运行首页按 WT 客户端、Proxy、QMT Agent 展示连接链路，以本代有效观测显示活动流数、监听和握手，并独立显示交易模式与账户环境，提供 Proxy 启停及刷新。右上角「设置」依次进入账户与能力、QMT Agent、客户端与权限、网络设置及常规设置。首次配对后进入同一套设置页面，账户能力与网络字段复用初始化表单。配置导入、导出及登录自启位于常规页，交易写入开关位于账户与能力页。填写有效账户即可为新配对预选读写，初始为只读；更换账户或环境清除预选。保存时确认写入范围，核验并登记新配对后才记录该配对的初始交易模式。沿用已有配对保留原模式。关闭窗口时，当前实例已停止则直接退出；有运行实例时可确认停止当前运行代并退出，或取消并返回管理器。停止并退出须等实例交回运行锁及本窗口的启动器退出，超时或运行代变化时保留窗口。

每个 Proxy 实例有一个持久化交易模式，初始为只读。所有已认证且绑定该账户的客户端共用该模式；证书不授予独立写权限。切换到读写须由本机管理器确认，并要求 Agent 已绑定账户且具备下单和撤单入口。新配对统一使用 v2 账户范围，由柜台核验证券交易条件。管理器配置 v2 省略逐证券规则，可导入规则为空的 v1 配置。已有配对保留原能力与白名单，旧查询 Agent 须由操作人重新配对后安装。新命令在实例交易日志的同一写事务中检查模式并登记受理，切回只读后仍可查询回报和原命令回执，已受理命令继续核对。实例交易日志记录模式变更，模式与配对身份绑定。历史补数仍由独立权限控制。

首次安装前，管理器提示操作者先在 QMT 创建同名 Python 模型，保存并编译成功，关闭编辑器后再安装。管理器将配对中的 `strategy.py` 安装到用户选定的 QMT 安装根下的 `python/<模型名>.py`。模型文件可创建，也可在操作人核实专用模型、停止模型并关闭编辑器后替换。安装前检查配对及脚本摘要，已有相同内容直接复用，变更前的原文件备份到私有配对目录。新文件自创建起限制访问，写完后原子替换并核验。启动 QMT 模型仍由用户在终端完成。QMT Agent 设置页显示脚本位置，首页展示进程、监听和 Agent 握手状态；离线或过期的状态不充当当前就绪。证书管理沿用实例 CA、绑定权限和认证注册表。远程观衡仅消费公开状态，不提供管理命令。

### Windows 本机管理的凭据与活动观测

签发、轮换与撤销由配对机本地管理员操作。登记库按证书指纹及客户端 UUID 管理，每次权限变更与操作审计在同一事务提交。撤销时核对界面所选证书的当前指纹，避免撤销刚轮换的凭据。撤销或轮换影响下一次 RPC 和已开流的下一次鉴权；已经受理的业务命令继续按原命令身份核对。管理器保护初始配对内置客户端，具备本地配对管理权的操作者可通过显式参数撤销；远端客户端使用各自的 CSR 登记及轮换。审计和证书清单仅在配对机读取。

管理器区分已注册、最近认证活动与实际运行中的流。一个空闲 gRPC 连接不发送业务请求时，服务端不能仅据此判断客户端离线。客户端有效期取叶证书与配对 CA 的最早截止，存续流发帧时重新检查时效。配对 CA 到期前应建立新配对并迁移客户端。活动快照在当前进程内累计；最后一次业务成功是 RPC 服务端成功处理查询或产生实际业务帧的 UTC 时间，空心跳和失败不推进业务时间。Agent 握手状态复用原 SHM 发布。公开状态只含有限业务类别、成功时刻与聚合流数，客户端 UUID、证书、账户、操作记录仅留在私有目录。

同一配对可另存监听地址、端口和 SDK 使用的证书名称。管理器通过当前版本比较及单次原子替换保存下一次启动的网络配置，并在页内提示生效时间。用户选择立即重启时确认对活动连接的影响。变更名称超出当前证书 SAN 时沿用实例 CA 和服务端密钥签发新证书。客户端保留已有身份，但需更新连接目标。配对、Agent 和交易日志继续归原实例。

### 八 ETF 的 wtpy 执行入口

Run-Strategy.cmd 读取连接配置，账户类型由 QMT Proxy 配对决定。客户端绑定配对来源、资金账户、独占状态目录和策略资金。首次接管从空的专用账户开始。八 ETF 在线输入由运行入口组装。WT 提供盘中 Tick，已认证的 Proxy 提供沪深交易日历、八证券已闭合的未复权及等比前复权日线和账户快照。首次运行固定历史窗口起点，后续随交易日扩展。份额、申赎等独立数据缺失时保留未知值。决策前核对原委托、成交及持仓，按已确认的开仓成交恢复周期，沿用同一持仓周期的退出记录。策略通过 wtpy 和 TraderQmtProxy 提交现金 ETF 限价单；真实持仓、可用资金、委托终态与逐笔成交来自同一配对的账户查询。一个账户同一时刻只推进一笔策略意图，优先处理减仓。提交前持久化意图和交易插件命令边界。重启时先核查原命令归属、券商成交和持仓；无法确定归属、结果或出现外部头寸时停止推进。交易授权在 Proxy 管理器中管理。
