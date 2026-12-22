# 观衡启动器与 Guanheng Server

启动器负责 Guanheng Server，Server 负责行情采集、市场观察与 WT 监控。日常操作见[操作手册](../apps/guanheng_manager/README.md)，历史验证范围见[联合交付记录](guanheng-joint-delivery.md)。

打开观衡后，日常工作都在同一个浏览器窗口完成。看账户和回测走业务页，改采集时间和检查服务日志走「系统管理」。服务端不能访问时，仍能用托盘里的观衡启动器查看启动日志、修正端口并重新启动。

```mermaid
flowchart TD
  L[观衡启动器] -->|启动、探活、故障恢复| S[Guanheng Server]
  U[电脑 Web 与 Android] -->|统一登录、业务页、系统管理| S
  S -->|独立进程| Q[QuoteFactory 采集调度]
  S -->|独立进程| O[市场观察]
  S -->|独立进程| W[WtMonSvr]
  W -->|WatchDog| T[在线策略]
  Q --> F[全推 Proxy]
  S --> B[业务 Proxy]
  T --> B
```

## 谁管什么

Windows 启动器使用 Win32 窗口和系统控件。按部署目录加锁，重复启动通过窗口消息唤醒已有实例。窗口默认居中、按显示器 DPI 缩放，仅在展开日志时增高。启停、读取状态和打开 Web 的请求在后台串行执行，界面线程只处理窗口消息和显示结果。

启动器没有对用户开放的 HTTP 端口。点击「打开观衡 Web」时，只打开已验证的当前访问网址。服务器本机、异地电脑、手机均需登录，登录后业务和系统管理同权。初始化观衡密码、忘记密码后的本机重置和服务无法启动时的救援由服务器本机完成。

受管 Server 的用户入口承载页面、登录、业务和系统管理。另一个回环入口只提供进程间通信，启动器用私有记录和服务身份验证本次启动、进程、配置版本与用户监听结果。任何一个入口启动失败均不标记就绪。两套互斥路由共用一个进程和一份业务资源。

- 启动器只有一个守护目标。关闭窗口后保留托盘，重复启动激活已有窗口。托盘退出前先暂停新任务并检查在途工作，确认后只停止 Guanheng Server，明确提示其他进程仍会运行。启动器不调度策略、采集或监控。
- Server 进程内运行 FastAPI 和服务守护模块。业务和管理共用同一登录会话。用户登录不授予内部进程身份。QMT 的配对管理、交易路由切换（`local_paper` / `qmt_counter`）和客户端证书签发与写权限（`writes_enabled`）仍在 QMT Proxy 管理器。
- 单停 WtMonSvr 和批量停服执行活动核对。批量仅停采集、观察和监控，Server 继续响应，核对结束恢复任务准入。完整停机的顺序是先在 Web 停止这三项，再退出启动器。
- Server 重启或异常退出时保留子服务。新进程按同一部署的独占锁、PID、创建时间和配置版本接管，身份不明时不发信号、不另起副本。Server 离线期间没有服务守护和调度干预。重开浏览器不会启动策略。

## 一份配置

默认维护 `build/guanheng-manager/guanheng.json`。初始化为首次部署生成它，已有部署沿用当前登记、路径和自定义设置。支持在停服后手动修改，启动时校验。两端系统管理均可配置用户监听、服务参数、基础服务自启、连接和策略登记。启动器在用户入口故障时提供本机恢复。保存时核对版本，失败保留上一份有效设置。发布后运行中的服务沿用原版本，按提示重启受影响的服务。

派生运行文件按版本保存，供原生程序和已经在跑的任务使用。无需手改。WT 登录材料、客户端私钥、会话、进程登记、行情数据与历史归档单独保存，不放进可导出的用户配置。

### 监听切换与任务保护

- 两端可以保存候选配置并提交激活意图。Server 负责校验、保存操作编号和交付回执。启动器读取持久化意图，串行执行重启，核对运行版本与候选版本。用户请求不直接结束 Server 进程。
- 先暂停新任务，再核对策略、回测、未决控制和归档状态。仍有活动或状态不明时不停止旧实例。两端都能看到阻断项，解决后继续，取消时按本次编号恢复准入。临时暂停不撤销计划，保留已核实运行的手工与计划停止、取消回测和查询。恢复时不补发错过的启动。
- 只在新实例两端口及登录入口验证通过后更新生效网址。失败时核对进程已退出，恢复最近可用的监听设置，保留其他配置和凭据。跨地址后重新登录，按原操作编号查结果。详见[保存、激活与失败恢复](guanheng-mobile-design.md#保存激活与失败恢复)。

## 验收

1. 首次和重复初始化、手工修改、并发保存与无效输入。保留已激活连接和本机私有材料。
2. 本机、远程电脑和手机登录后管理权限一致。验证匿名请求、跨站变更、旧票据和通过用户入口访问内部路由均被拒绝。
3. 独立和批量启停三项服务，核对活动阻断、停机后的任务准入及 Server 可用性。
4. 单独重启 Server，核对原有服务 PID。异常退出后仅恢复 Server。监听切换不创建策略启动操作、不重放旧请求、不改 QMT Proxy。既有计划按原准入规则恢复。

---

## 一、部署边界与进程归属

QMT 终端、Agent 和 Proxy 部署在 Windows 前置机。观衡、QuoteFactory 与在线策略可以同机运行，也可通过独立的业务连接和全推连接访问前置机。在线策略需要访问 QuoteFactory 写入的本地行情目录。部署关系见[系统拓扑](overview.md#二架构设计原则与全局拓扑)。

| 模块 / 进程 | 所属管理器 / 责任方 | 说明 |
|---|---|---|
| QMT Agent 安装与配对、业务 Proxy、全推 Proxy | `QMT Proxy Manager` | 守护 SHM ↔ gRPC 网关进程 |
| 本地仿真券商（`local_paper` ↔ `qmt_counter` 双账本切换与重置） | `QMT Proxy Manager` | Proxy 内部双账本路由与代际隔离 |
| 客户端证书签发、轮换、吊销、读写授权（`writes_enabled`） | `QMT Proxy Manager` | CA 私钥唯一持有者 |
| 观衡 Web 与管理接口 | 观衡启动器守护 Guanheng Server | [app.py](../apps/guanheng/guanheng_app/app.py) 提供业务页面与接口，业务只读连接负责查询行情和账户 |
| 行情采集与归档 | Guanheng Server 守护采集服务 | 采集服务通过包装进程启动唯一的 QuoteFactory，并从全推 Proxy 查询和发布正式 K 线 |
| 市场观察、WtMonSvr | Guanheng Server | 独立进程，可分别启停 |
| 在线策略 | 观衡经 WatchDog 启动，或从 CLI 启动 | 两个入口使用相同宿主，按实例及账户协调运行 |
| 回测作业 | 观衡任务管理或 CLI | 用独立进程读取本地历史或样本，回测结果与行情归档分开存放 |

---

## 二、核心交易安全与上游协议契约

### 2.1 交易身份五元组与跨路由 / 跨账本强制隔离

切换路由、重新配对或重置仿真账本都会改变策略实际操作的账户；仅有证书可写标志和策略 `enable_execution` 不足以表达操作员同意在哪个账户环境下执行交易。**强制规则：在线策略运行期间不得自动跨交易路由、跨账户绑定或跨仿真账本继续执行交易。**

**统一启动确认身份五元组**（用户确认启动在线策略时固化，由启动层、C++ [LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp)、[TradeState.h](../src/QmtAdapters/trader/TradeState.h)和 WT `generated/` 恢复记录共同核验；策略自身算法无需感知环境分支）：

```json
{
  "source_id": "gjzq",
  "binding_id": "gjzq-live",
  "active_trade_route": "local_paper",
  "route_epoch": 3,
  "paper_ledger_generation": "7c9e6679-7425-40de-944b-e07fc1f90ae7"
}
```

- **全链路代际绑定**：
  - 账户查询及每一分页的 `AccountObservation` 均携带 `active_trade_route` 与 `process_generation`（在已有 `account_environment`、`route_epoch` 基础上补齐；本地仿真另携带 `paper_ledger_generation`，参见 [paper_ledger.py](../src/QmtAdapters/proxy/paper_ledger.py#L53)、[trade_route.py](../src/QmtAdapters/proxy/trade_route.py#L115)）；
  - 回报订阅 `WatchTradeReports`、[orders.proto](../proto/qmt/proxy/v1/orders.proto) 下单 `PlaceLimitOrder`、撤单 `CancelOrder` 及按命令号核对结果请求均携带客户端预期交易身份约束字段；
  - Proxy 在受理交易写入前同时核验：请求预期身份与当前生效身份一致、路由已提交（`route_committed`）、证书当前 `writes_enabled == true`、且客户端已完成当前代四项基线对账。**跨代拒绝，严禁拿旧操作向新账本重试；未携带新约束字段的旧写客户端禁止执行交易写入并提示升级。**
- **策略启动与断线重连判定表**：

| 发生事件 | 策略与 Trader 行为规则 |
|---|---|
| 策略确认前与实际启动之间路由/账本变化 | 策略启动前二次核验，不一致直接拒绝启动 |
| 网络短暂断开 | 允许重连并重新核验身份五元组与基线 |
| Proxy **同路由、同账本**重启（仅 `process_generation` 改变） | 废弃在途样本并停止写入。已启动的受管策略退出，重新预览启动并完成四项对账，避免重复发布初始持仓 |
| `local_paper` ↔ `qmt_counter` 路由切换 | **立即停止原策略写入并退出恢复**，即使两端均为空仓也禁止沿用旧状态；`WatchDog` 自动重启不得自动接受新路由，须重新确认启动 |
| 账户绑定（`binding_id` / `source_id`）变化 | **立即停止交易**，拒绝加载原 `state.sqlite` 与 WT 目标持仓 |
| 仿真账本重置（`paper_ledger_generation` 改变） | **立即停止交易**（哪怕 `route_epoch` 未变，也防止原策略沿用重置前持仓记忆）；重置中断未确认时禁止恢复写入 |
| 路由状态不可达或无法核实 | **禁止交易**，游标与未决命令按来源和代际严格隔离 |

> [!NOTE]
> 虽已有 [trades.py](../src/QmtAdapters/proxy/trades.py#L705) 在解析游标前拦截未对账客户端并返回 `OUT_OF_RANGE`，但不能替代启动身份绑定——新增预期身份校验可彻底阻断「同一客户端已完成新代对账后，迟到的旧进程或旧会话请求继续写入新账本」的窗口。

### 2.2 `GetRuntimeInfo` 分层视图、在线鉴权与提交核验

同机与异机部署不再读取前置机配对目录的 `proxy.json`、`.manager/trade_route.json` 与 `process.json`，统一通过新增只读 gRPC 接口获取运行状态：

```protobuf
rpc GetRuntimeInfo(RuntimeInfoRequest) returns (RuntimeInfo);
```

- **不走主动通知协议，沿用 Proxy 本机状态核验**：只有 Proxy 自身读取配对私有文件。`GetRuntimeInfo` **严禁发起 QMT 共享内存（SHM）业务查询，严禁占用交易账本锁 `trade_lock`**；保留 [identity.py](../src/QmtAdapters/proxy/identity.py#L247) 实时证书权限核验与 [trades.py](../src/QmtAdapters/proxy/trades.py#L330) 本地路由提交核验，运行状态优先返回一致性内存快照。针对文件 `st_mtime_ns` 粒度限制与同大小替换场景，应配合内容哈希/状态复核，确认异常或状态不可核实时明确返回不可用，绝不放行未确认写入，移除未经测量的微秒级耗时承诺。
- **按客户端证书权限裁剪返回值**（不包含管理器数据库内部的 `instance_id`）：

| 视图节点 | 返回条件 | 包含字段 |
|---|---|---|
| **公共** | 所有有效 mTLS 客户端 | `api_version`、`proxy_build`、`capabilities`、`role`、`source_id`、`process_generation`、`server_time_ms`、`agent_ready` |
| **行情** | 所有有效 mTLS 客户端 | 客户端有效 `operations`、实际 `calendar_coverage`、`calendar_version`、证券资料版本 `instrument_version` |
| **账户** | **仅当客户端证书具备账户绑定授权时返回**（纯行情或全推证书整块省略） | `binding_id`、`active_trade_route`、`account_environment`、`route_epoch`、`route_committed`、`writes_enabled`、当前已观测的 `trading_day`，以及本地仿真路由下的 `paper_ledger_generation` 与 `paper_rules` |

明确区分：**`route_committed`（路由已提交）、`writes_enabled`（证书可写）、通道已对账** 为三个独立条件；Proxy 可达但路由未提交时返回未确认，连接断开时客户端只显示「不可达」，绝不能凭断连推断切换成功或失败。

受管启动以交易身份五元组、CA 文件和客户端身份文件的摘要计算 `recovery_id`。管理器在预览和确认时检查恢复目录，策略进程在实际使用前复核。切换账本会产生独立目录，原账户数据保留。仅 Proxy 进程重启时，原目录仍可用于重新对账。策略收到的 `process_generation` 必须与确认时相同。

### 2.3 gRPC 准入过载保护与撤单通道保障

[server.py](../src/QmtAdapters/proxy/server.py) 在 gRPC 处理函数入口对长流和普通 RPC 共用非阻塞名额。线程数不少于 6 时扣除两个名额，较小的池扣除一个，最低并发为 1。超额返回 `RESOURCE_EXHAUSTED`。`GetRuntimeInfo`、`GetCommand` 和 `CancelOrder` 不占这组名额。

拦截器包裹的函数由共享线程池执行，请求仍可能先排队。撤单还要等待交易锁和共享内存队列。此设计限制慢调用并发，无法承诺独立线程或固定撤单延迟。若压测发现排队时间不可接受，应在调度层拆分执行池。

- **验收与界面约束**：压测中分别测量状态查询（`GetRuntimeInfo`）、撤单接纳（`CancelOrder`）与模拟 Agent 回执的排队延迟、P95/P99 与拒绝率；界面与客户端**严禁把「撤单 RPC 已受理」直接展示成「撤单已成功」**（仍需以回报流为准）。

### 2.4 跨机默认 CSR 签发、本地 4 文件材料与管理器 Web 安全边界

- **凭据生成与最小权限**：
  - **异机部署默认走 CSR 流程**：在 `Guanheng Manager` 使用端本地生成私钥与 CSR（复用 [identity.py](../src/QmtAdapters/proxy/identity.py#L107-L382) `initialize` → 前置机 `issue` → 使用端核验 CA 公钥后 `activate`），CA 私钥与客户端私钥均不跨机拷贝；
  - **同机部署保留快捷接入**，普通配置导出包（`v3`）绝不包含私钥；
  - `Guanheng Manager` 导入或激活后在本地按用途隔离目录（**业务只读 / 全推只读 / 策略交易**三套独立凭据），并自动派生兼容现有 [python_client.py](../src/QmtAdapters/sdk/python_client.py#L29)、[LiveParser.cpp](../src/QmtAdapters/parser/LiveParser.cpp#L36) 与 [LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp#L63) 的 **`client.id` 文件与含 `client_id_file` 的本机运行配置**（对外标准包仍保持 `client.json` + `ca.pem` + `client.pem` + `client.key` 4 文件形态，后续再升级 SDK 统一从 `client.json` 读取）；
  - 明确记录 Proxy 监听地址、客户端实际访问名称（同步沿用 [network.py](../src/QmtAdapters/manager/network.py#L49) SAN 更新逻辑）、允许访问主机及证书轮换后的客户端重连流程；
  - **客观安全声明**：在同一操作系统用户下运行各服务时，仅保证各服务配置文件引用不同凭据路径的职责隔离；若要求操作系统级阻止其他服务进程读取策略交易私钥，须部署在独立系统服务账户或分机环境中并配以 OS ACL / `0600` 权限。
- **本地路径分工与管理器 Web 安全边界**：
  - **工程运行目录**（`build/guanheng-manager/`）：存放配置库 `guanheng-manager.sqlite3`、各服务生成的运行配置 `config/`、接入连接 `connections/`、自动同步的 `cache/` 与日志 `logs/`；
  - **系统用户私有状态目录**（Windows `%LOCALAPPDATA%\Guanheng\GuanhengManager`，Linux `$XDG_STATE_HOME/guanheng-manager`）按部署区分凭据摘要、进程就绪记录、服务身份、退出意图和自启配置。受管 Server 的业务和管理请求共用登录会话，写请求验证 `Origin` 与防伪令牌。启动器从私有记录发现动态进程端口，并用独立令牌核验就绪。旧版票据代码保留在兼容测试用的独立管理器实现中。

#### 启动预检与进程间通信

[观衡策略控制](../apps/guanheng/guanheng_app/strategy_control.py)读取部署配置，计算同一份内容的摘要，复用 [QmtProxyDriver](../strategies/host/drivers.py) 核对实时身份。确认启动时重新核对目标。策略宿主在启动时独立完成连接与账户检查，浏览器只接收预览和操作结果。业务连接、策略连接与全推连接的凭据彼此独立。

受管 Server 的内部回环入口提供 `/internal/server-ready`、`/internal/activity` 和 `/internal/drain/{id}` 等进程核验和任务暂停接口。用户登录会话与内部服务凭据分别验证。策略启停流程见[确认与执行](guanheng-web-design.md#确认与执行)。

### 2.5 公共协议桩解耦与一次性 Agent 升级

- [server.py](../src/QmtAdapters/proxy/server.py) 从随包 proto 生成运行期桩，保留旧配对的完整性核验。[manifest.py](../src/QmtAdapters/proxy/manifest.py#L10) 将生成源码纳入 `pair.json` 完整性校验。由 `QMT Proxy`、`Guanheng Manager`、观衡及客户端分别随程序发行版本加载匹配的公共协议桩（`qmt/proxy/v1`）；升级已有配对的 Agent 脚本和 `sdk/` 协议桩时，须通过 QMT Proxy 管理器在停机排他锁下执行受控的「原地更新配对」（[install.py](../src/QmtAdapters/manager/install.py#L135) `refresh_pair`，备份旧产物并原子重签 `pair.json`），禁止手工绕过清单私自替换配对文件。
- 新版增加跨版本兼容性检查（RPC 不存在、字段缺失、能力不足时的明确提示），且**旧静态 Agent 模型须完成一次性的模型生成与升级重装**（按全新部署验收）；完成此轮升级后，后续新增股票/ETF 上市与跨年度交易日历更新均无需再重装 QMT 中的 Agent。

---

## 三、观衡账户直查、前后端协同与跨机时钟同步

### 3.1 观衡账户直查链路与单飞缓存状态机

观衡 Web 复用行情 mTLS gRPC 连接向业务 Proxy 直查账户（[app.py](../apps/guanheng/guanheng_app/app.py#L115-L132)、[qmt_account_observation.py](../apps/guanheng/guanheng_app/qmt_account_observation.py#L144-L249)、[guanheng_start.py](../scripts/project_support/guanheng_start.py#L113-L118)），彻底取消后台 15 秒账户采集常驻进程：

```text
页面请求账户概览 (/v1/ui/account/overview)
        │
        ▼
调用 GetRuntimeInfo 核验路由、授权与切换状态 (纯状态核验，不阻塞在账本锁上)
        │
        ├── 来源不可达 / 未提交 / 切换中 / 撤权 / 代际变化 ──► 立即清空全部账户缓存，禁止返回旧代数据
        ▼
路由已确认 → 按来源、交易日和分项分别计龄，同一项只允许一个在途刷新
        ├── 缓存年龄 ≤ 3s 且同路由同授权 ──────────────────► 直接返回缓存
        └── 缓存过期
              ├── 缓存 ≤ 10s (SWR 容忍期) ──────────────────► 返回同代旧缓存 + 触发单飞后台异步刷新
              └── 首次或 > 10s ─────────────────────────────► 移除该项旧值，同一 HTTP 请求总预算 10s
                                                              写回前二次校验代际/连接一致，旧任务禁止覆盖或清除新缓存
```

Web 通过公共协议桩与业务只读连接取得运行身份，不再依赖前置机配对文件。单项普通失败只影响该项，分页未齐不能发布。身份不一致、撤权、路由或账本变化时四项同时失效。交易日来自账户观测，日切先清空旧日记录，无法确认当日时不能回用旧日缓存。前端按每项剩余有效期刷新或移除旧值，不等待原有的 15 秒轮询。具体规则见[观衡 Web 设计第五节](guanheng-web-design.md#五账户与交易记录)。

### 3.2 前后端刷新协同与跨机时钟校验

- **前端 `15s` 轮询与轻量状态感知**：当前 [useAccountReadView.ts](../apps/guanheng/console/src/workspace/useAccountReadView.ts#L15) 默认 `refetchInterval: 15_000`。为避免后端失效后浏览器仍展示旧值：
  - **后端口径**：自路由切换或撤权时刻起，**下一次账户请求绝不返回旧代数据**；
  - **前端口径**：针对**在线可见页面**增加轻量路由/连接状态探测（或 SSE/事件通知），且窗口重获焦点时先核验状态；一旦检测到路由变化，**立即清空前端展示的资金、持仓、委托和成交**；若状态连接中断，立即显示「来源失联」提示，禁止继续将旧数值当作当前账户状态（无须为检测变化而每 1 秒重查全套账户数据）。
- **跨机时钟同步与时间戳边界**：
  - 双机部署启用 NTP 对时，管理器按往返中点估算偏差并展示。服务端时间在请求发出前 2 秒或收到回复后 2 秒以外时，标记上游异常，阻止账户回用与在线预检；
  - 统一校验 [qmt_account_observation.py](../apps/guanheng/guanheng_app/qmt_account_observation.py#L192) 与 [accountApi.ts](../apps/guanheng/console/src/workspace/accountApi.ts#L180)，分别记录并校验 **来源产生时间、本地收到时间、快照发布时间**；
  - 所有缓存过期计时统一使用**单调时钟**，且**严禁因为账户展示容忍 `10s` 旧缓存而延长任何交易命令的过期截止时间**。

---

## 四、策略行情与全推归档

### 4.1 采集配置与策略数据源

「系统管理 → 行情采集」管理 `storage_root`、`collection.contracts` 和 `collection.archive_time`。采集服务固定关闭逐笔存储及原生历史转存。管理器发布 `market_data.json`，提供路径、交易时段和日历。策略清单按运行模式选择数据源。

以下是使用本地原价的 CTA 清单节选。完整示例见 [ETF 均线与区间突破](../strategies/wtpy_demos/cta_signal_lab/strategy.json)。

```json
{
  "market_data": {
    "online": {"mode": "wt_local", "adjustment": "none", "require_complete": true},
    "backtest": {"mode": "wt_local", "adjustment": "none", "require_complete": true}
  }
}
```

| 运行方式 | 数据与检查 |
| --- | --- |
| 在线 CTA 和 HFT | 业务 Proxy 供实时 Tick。原生 Reader 读 `history/rt` 与 `history/his`，不自动补线 |
| 正式 CTA 回测 | 读取原价 K 线 DSB、日历与合约资料。声明周期的文件要有序且回测区间内有数据，预热由策略判断 |
| 正式 HFT 回测 | 另备逐日 Tick DSB，策略的 `market_data.backtest.archive_tick` 须为 `true`。该字段不改变采集设置 |
| 显式示例回测 | `sample_csv` 仅供声明允许样本的示例使用。DualThrust 读 CSV，HFT 读 IF 逐笔 DSB。正式运行不回退到示例 |

采集服务将复权因子写入 `factors/`。托管策略用原价，原生复权能力需单独配置。详见[目录与取线规则](specs/qmt-raw-bars-loader.md)。

### 4.2 动态全推规则、按日固化的归档清单与统一交易日历

- [全推 Agent](../src/QmtAdapters/agent/market.py) 订阅沪深市场。Proxy 合并订阅，按凭据和实际订阅范围分发。
- 采集服务通过 [ListInstruments](../proto/qmt/proxy/v1/reference.proto) 分页读取目录，核对版本、产品类型及上市和退市时间，按可选白名单筛选。在 Writer 启动前保存 `work/manifests/YYYYMMDD.json`，当日重启复用该清单。
- 每日归档和按日重试沿用目标交易日的清单。手工区间补数可以另选证券、日期及周期。使用最近清单提交区间任务时，不能据此推断历史成分股。
- **全链路版本化交易日历**：[内置休市表](../src/QmtAdapters/proxy/readonly.example.json) 仅作初始覆盖。后续按[日历发布流程](qmt-market-collection.md)安装审核版本，重启 Proxy 后切换，SHM 握手配对保持不变。使用**单一版本化交易日历**同步覆盖：QMT Agent、QMT Proxy、本地仿真券商、`QuoteFactory`、盘后归档与 WT 策略/回测；明确维护方、来源校验、更新生效时点与回滚策略，日历覆盖未知时立即停止依赖该日期的操作并告警提示。

---

## 五、单 Writer 进程保护、服务守护、配置与跨机交接

### 5.1 单 Writer 包装进程 + OS 级生命周期保护

受管入口在本地磁盘上为每个采集工作区限制单个 Writer。独立运行的 QuoteFactory 需要自行保证不会向相同目录写入。

- **Windows（挂起创建 + 独占 Job Object）**：
  1. 包装进程先占用工作区独占锁（`msvcrt.locking`）；
  2. 以 `CREATE_SUSPENDED` **挂起状态**创建 `QuoteFactory.exe` 子进程；
  3. 立即将其加入包装进程独占的 **Job Object**（配置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，显式关闭句柄继承防止被泄漏或意外继承导致最后一个 Job 句柄未关闭，参见 Microsoft Job Objects 生命周期规范），同时在锁内记录 `(PID, 进程创建时间, capture_generation)` 后再执行 `ResumeThread` 恢复子进程；
  4. 停止时写 `quotefactory.stop` 并发送 `CTRL_BREAK_EVENT` 等待写盘，超时关闭 Job / 强杀进程树；目录锁释放后仍须结合 PID 与创建时间核认旧 Writer 确已退出，才允许重新启动。
- **Linux（跨 `exec` 继承锁 + 身份复核）**：由启动器打开工作区锁文件并允许跨 `exec` 继承给原生 `QuoteFactory` 进程持续持有，配合 `start_new_session` 进程组、父进程身份复核与 `prctl(PR_SET_PDEATHSIG)` 作为补充；异常强杀后标记当期捕获缺口并触发校验恢复。
- 采集服务启动及跨日时核对本地与全推 Proxy 的交易日历。按上海时间 08:00 起冻结当日证券清单，09:00 至 15:00 期间条件满足时优先启动 Writer。上个交易日的归档和因子按已有进度分批恢复。盘中无 Tick 的计时分别从 09:30、13:00 开始。15:05 起停策略，默认 15:55 仍未确认排空时，采集器提前停止 Writer。正常情况下，Writer 于 16:00 开始收盘并清理 DMB。默认 22:00 从全推 Proxy 全量归档当天 K 线，独立于 Writer 清理进度。Writer 关闭历史转存和 Tick 落盘。
- 以前交易日的手工补数可在盘中运行。重试进行中保留原回执，失败或未满足条件的日期不能阻塞其他日期。在观衡 Web 查看正式回执、重试进度和以往待补项。
- **全局归档锁与故障覆盖**：保留覆盖整个 `market-data/history` 根目录的全局归档锁（[collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py#L161)），防止不同日期的 `publish_day` 并发改写同一只证券的跨日/日线 DSB。测试须覆盖包装进程在「创建前 / 挂起绑定前 / 登记前 / 恢复后 / 盘中写盘」五个故障点崩溃的场景。交易时段上游正常而长时间无数据时仅告警并标记缺口，排查订阅与心跳，严禁仅因无 Tick 强杀重启。

### 5.2 服务就绪判定、守护边界与完全退出策略

| 服务单元 | 业务就绪判定规则 | 异常 / 降级处理 |
|---|---|---|
| **上游业务 Proxy** | gRPC `GetRuntimeInfo` 可达且 `agent_ready == true`（若该连接带 `account` 节点则同步核对 `route_committed`） | 不可用时观衡仍可启动访问本地回测、自选与本地缓存 |
| **上游全推 Proxy** | gRPC `GetRuntimeInfo` 可达且 `agent_ready == true` | 未就绪时告警等待，不盲目重启 `QuoteFactory` |
| **`QuoteFactory`** | 包装进程 & 原生 Writer 存活；盘中校验心跳与捕获状态，休市标「等待开市」 | 周末、节假日或午休无 Tick 不重启 |
| **Guanheng Server** | 启动器通过内部回环 `/internal/server-ready` 核验实例 | 启动器负责 Server 的恢复，Server 接管已在运行的独立服务 |
| **`WtMonSvr`** | 监听端口存活且登录查询策略组成功；**恢复拉起后先核对存量策略与登记，状态未知时禁止重发启动** | `Guanheng Manager` 绝不直接拉起或守护在线策略 |

Web 持久化每次启动的独立运行编号和描述摘要，WatchDog 登记引用该描述。策略运行端独立更新心跳和已确认的委托归属。管理器仅消费运行摘要，重新接管前核对 WatchDog 登记、PID 与创建时间、运行编号和心跳。执行证据不完整时显示待核实，禁止以最近一次登记推断当前运行。详见[Web 设计第四节](guanheng-web-design.md#四在线策略从预览到退出)。

Guardian 持久化各受管进程的自动启动意图、连续失败次数和下次重试时间。进程持续健康后重置失败次数，手工停止后取消自动重试。

**停机顺序**。关闭启动器窗口后托盘仍在。完整停机先从 Web 停止三项基础服务，再从托盘退出。单独退出启动器时，服务活动核对通过后停止 Server，已启动的独立服务仍可能继续运行。启动器不会关闭 QMT 终端和 QMT Proxy。

| 当前状态 | 操作 |
| --- | --- |
| 在线策略运行中 | 在观衡停止并等候进程退出。策略停止不撤销已有委托 |
| 回测或归档进行中 | 等待结束，或按对应任务的取消流程核实退出 |
| 监控失联或身份不明 | 暂停停机，核对 WatchDog、登记和进程身份 |
| 停止超时 | 查看未停止清单和日志，保留运行证据 |

#### 退出中断时的恢复

1. 管理器先持久化退出意图和唯一编号，再用同一编号调用 Web 暂停接口。Web 持久化后才返回清单。检查时继续核对 WatchDog 和归档，查询失败不能按零任务处理。
2. 管理器重启先读取 `GET /internal/activity` 的 `active_drain_id`、`drain_started_at` 和完整性。与已保存退出意图一致时重新核对活动任务，继续退出前重新确认涉及停止或取消的操作。暂停请求若丢失，可按原编号重发。
3. 用户放弃退出或已确认无继续退出意图时，管理器用查询到的当前编号显式解除暂停并核对结果。编号冲突、意图不明或双方失联时提示人工核实，不按超时自动解冻。Web 重启先恢复暂停状态。正常退出后，下次启动先核对上次退出完成记录，再按原编号解除残留暂停。
4. 状态查询、停止与取消任务在暂停期间仍可用。活动清单覆盖已受理未执行的操作和待核实的任务。回测恢复与半成品处理按[Web 设计第六节](guanheng-web-design.md#六从回测到在线运行)执行。

### 5.3 配置发布与采集交接

用户维护 `guanheng.json`。服务按版本发布 `guanheng.local.json`、`collection.json`、`market_data.json` 等运行配置。正式行情根目录为 `<storage_root>/history`，回测报告默认在工程的 `build/backtests`。运行编号与进程状态保存在独立目录。用户设置不包含交易私钥。

采集服务接管时须核对旧进程和工作区锁。保留已有正式归档、回执、清单、日历和复权因子。详细步骤见[采集交接](qmt-market-collection.md#旧版采集交接)。

## 六、跨平台三级支持与七分组界面信息架构

### 6.1 跨平台三级支持与兼容性清单

| 平台 | 当前定位与验证要求 |
|---|---|
| **Windows x64** | **主交付平台**：完整部署、桌面托盘与 Edge `--app`、C++ 插件与 `QuoteFactory` 构建、实盘只读与隔离仿真全链路验收 |
| **Linux x64** | **目标后端平台**：Python 管理与协议逻辑编码期原生兼容；**后续开启 Linux 原生构建部署前必须专项核验下述 7 项** |
| **macOS** | **开发与回归平台**：管理器后端、离线 Web UI 与 Python mock 集成测试验证 |

- **Python 阶段必须遵循的 4 项编码规范**（参考 [collection.py](../src/QmtAdapters/manager/collection.py#L146-L181) 与 [CMakeLists.txt](../src/QmtAdapters/CMakeLists.txt#L54-L81)）：① 二进制解析按平台区分 `.exe`/`*.dll` vs 无后缀/`lib*.so`；② 进程组停止按平台区分 `CREATE_NEW_PROCESS_GROUP` + `CTRL_BREAK_EVENT` vs `start_new_session` + `killpg(SIGTERM/SIGKILL)`；③ 文件锁统一 `msvcrt.locking` / `fcntl.flock` 且全用 `pathlib.Path`；④ 状态与桌面集成区分 Windows `%LOCALAPPDATA%` + [tray.py](../src/QmtAdapters/manager/tray.py) vs Linux `$XDG_STATE_HOME` + `--headless` / `systemd`。
- **开启 Linux 原生部署前的 7 项必测项**：① C++ ABI 兼容；② `.so` `LD_LIBRARY_PATH` / RPATH；③ 原生 `Writer` 收到 `SIGTERM` 刷盘行为；④ `fcntl.flock`、`mmap` 与 `os.replace` 替换 DSB；⑤ `start_new_session` 进程树无孤儿泄漏；⑥ 原生与 Python 严格锁定 `Asia/Shanghai` 时区；⑦ `wtpy` 内置 `.so` 与自编插件符号兼容。

### 6.2 观衡 Web 系统管理

[管理工作区](../apps/guanheng/console/src/workspace/management/ManagementWorkspace.tsx)提供运行总览、上游网关连接、市场观察、行情采集、WT 策略服务、日志与诊断、系统设置。登录与安全按会话显示。策略组启停和回测提交分别在业务页完成。行情采集页管理行情根目录、自选清单和 QMT 正式归档时间。Writer 的收盘时间来自原生配置。详见[系统管理入口](guanheng-web-design.md#系统管理入口)。

## 七、异常与边界场景验收

| # | 测试 / 故障注入场景 | 预期系统行为与验收标准 |
|---|---|---|
| 1 | 未启动 QMT 终端 | 观衡正常打开，支持查看本地回测报告、自选股与已有观察库 |
| 2 | 未启动业务 Proxy | 行情与账户明确不可用，观衡其他本地页面与功能正常 |
| 3 | 未启动全推 Proxy | 业务行情连接独立。采集无法更新分钟 DMB 或发布正式历史，依赖这些文件的策略可能无法预热或产生信号 |
| 4 | QMT Agent 断开后重新握手 | SHM 通道与 `GetRuntimeInfo` 状态自动恢复就绪 |
| 5 | `WtMonSvr` 监控服务崩溃 | Guardian 拉起 `WtMonSvr` 并先核对存量策略状态，绝不重复启动运行中的策略 |
| 6 | `QuoteFactory` 包装进程在启动各阶段崩溃 | OS Job Object / 继承锁确保原生 `QuoteFactory` 同步终止，绝不产生第二个 Writer |
| 7 | 盘后归档过程中意外断电 / 中断 | 全局归档锁释放后重启，按当日固化清单从上次持久化进度接续发布 |
| 8 | A 股新股或新 ETF 上市 | 按下一份日清单纳入。使用固定白名单时同步更新白名单 |
| 9 | 历史交易日归档重新执行 | 严格引用该历史日当时固化的证券清单，不受之后新上市标的干扰 |
| 10 | 撤销或变更客户端证书权限 | 服务端实时鉴权，`GetRuntimeInfo` 与后续 RPC 立即按新权限拦截或降级 |
| 11 | 本地仿真切换为 QMT 柜台（或重置仿真账本） | 原在线策略立即停止交易写入、拒绝旧账本记忆；前端账户缓存立刻清零作废 |
| 12 | QMT 柜台查询超时或慢分页拥堵 | 行情与本地页面仍可使用，非阻塞准入控制保护 `GetRuntimeInfo` 与撤单通道可探测 |
| 13 | 跨年运行（2026-12 → 2027-01） | 版本化日历覆盖到位，本地仿真日切、行情查询、全推采集与归档均正常 |
| 14 | 本地历史不足且 Proxy 离线 | CTA 主周期预热不足时跳过计算，正式回测预检不通过时退出，均不回退到示例数据 |
| 15 | 两个管理器分机跨网部署 | 全链路通过 CSR 凭据、4 文件配置与 gRPC 完成认证与路由识别，无需互访对方私有目录 |
