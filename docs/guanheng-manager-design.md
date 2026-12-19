# 观衡启动器与 Guanheng Server

> 下文“谁管什么”至“验收”为目标设计。受管 Server 已在本机接入统一登录，并把探活和活动核对迁到独立进程端口。实际部署按[操作手册](../apps/guanheng_manager/README.md)执行，远程监听的计划见[开发与验收](guanheng-mobile-delivery.md)。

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

# 历史设计与协议依据

以下保留原方案的协议、交易约束和验收依据。涉及桌面管理器托管四个进程、旧端口控制台、配置入口和退出范围的描述已由上文取代。部署请按[观衡操作手册](../apps/guanheng_manager/README.md)执行，实测范围见[联合交付记录](guanheng-joint-delivery.md)。


> [!NOTE]
> 本文结合[合并评审](guanheng-manager-review.md)，规定方案 B 的双管理器职责、接入协议、配置发布与进程托管。观衡业务页面及 API 以[观衡 Web 客户端与服务端设计](guanheng-web-design.md)为准，两份设计按第七节同步开发、联合验收。第一版保留 WonderTrader 原生 C++ 内核。本轮实现范围和待验项目见[联合交付记录](guanheng-joint-delivery.md)。运行基线见[系统设计](system-design.md)与[部署与验证](qmt-setup.md)。

---

## 一、背景、选型对比与双管理器职责边界

### 1.1 现状痛点与方案 A / B 选型对比

当前 `QMT Proxy Manager` 已具备本机离线 Web 控制台、Win32 系统托盘、Guardian 进程守护与双账本路由切换能力，但应用与策略侧仍有三处结构性短板：

1. **核心服务依赖命令行前台窗口**：[start-guanheng.cmd](../scripts/start-guanheng.cmd) 与 [start-wt-monitor.cmd](../scripts/start-wt-monitor.cmd) 分别调用 [windows.py](../scripts/project_support/windows.py) 在前台终端运行 `guanheng-console` 与 `WtMonSvr`；`guanheng-observation --daemon` 也缺少统一可视化托管与异常恢复。
2. **`QuoteFactory` 错位耦合在 QMT 前置机内**：`QuoteFactory` 上游只通过 `ParserQmtProxy` 与 `QueryBars` 调用全推 Proxy 的 mTLS gRPC 接口，不接触 QMT 共享内存（SHM）；其下游产物（盘中 `.dmb` 与盘后 `.dsb`）必须由同机 WT 在线策略（`WtDataReader`）和回测引擎（`WtBtEngine`）通过本地磁盘 / 内存映射直读。
3. **跨机、跨年与跨路由一致性受限**：现有实现依赖直接读取前置机 `.manager/`、`proxy.json` 与 `pair/sdk`，全推配对固化代码表且日历硬编码至 `2026-12-31`，同时缺少策略运行时对路由与仿真账本重置代际的强制绑定。

针对观衡与 WT 侧托管，对比了两种拆分方式，最终确定采用 **方案 B**：

| 选型 | 组织方式 | 适用场景与取舍 |
|---|---|---|
| **方案 A（单管理器合并）** | 将观衡 Web、`WtMonSvr` 与市场观察直接并入现有 `QMT Proxy Manager` | **适合长期全套服务只在一台 Windows 上运行**：单托盘体验，但无法把「观衡 + 策略 + QuoteFactory」干净拆到独立 Linux/Windows 服务器 |
| **方案 B（双管理器解耦 · 本文方案）** | 拆为两个独立管理器：`QMT Proxy Manager` 专注券商柜台网关；`Guanheng Manager` 专注观衡、WT 宿主与 `QuoteFactory` 落盘归档 | **兼顾单机一体化与后续异机/跨平台演进**：QMT 前置机保持极简轻量化，且 `QuoteFactory` 就近贴合策略与回测的本地数据消费端，既可同机共处也可随时分机迁移至 Linux |

> [!IMPORTANT]
> **跨平台演进原则：部署期先行 Windows，代码期原生兼容 Linux。**
> 现阶段实际生产仍优先在 **Windows x64** 完成完整部署与实机验收，**暂不实施 Linux 生产部署**；但鉴于策略宿主与观衡后续确定迁往 Linux 运行，所有 Python 管理服务、协议逻辑与路径处理自开发第一天起即须满足 Windows + Linux（POSIX）双平台兼容，避免二次重构。

### 1.2 双管理器总体拓扑与模块归属

```text
┌─────────── QMT 所在电脑（Windows · 纯柜台前置机）───────────┐
│                                                             │
│                    QMT Proxy Manager                        │
│                      │           │                          │
│                 业务 Proxy    全推 Proxy                     │
│                   18443        18444                        │
│                      │           │                          │
│                 业务 Agent    全推 Agent                     │
│                      └─────┬─────┘                          │
│                        券商 QMT 终端                        │
└──────────────────────┬───────────┬──────────────────────────┘
                       │           │
             mTLS gRPC │           │ mTLS gRPC
    (行情/历史/直查账户/下单)        │ (只读全推 Tick/盘后补数)
                       │           │
┌──────────────────────┼───────────┼──────────────────────────┐
│                      │           │                          │
│                 Guanheng Manager                            │
│                      │           │                          │
│          ┌───────────┴───┐   QuoteFactory 包装/守护          │
│          │               │       │                          │
│       观衡 Web        WtMonSvr   ├── market-data/work/market│
│   (含直查账户与行情)      │      │      (.dmb 盘中工作区)    │
│                       WatchDog   └── market-data/history    │
│                          │              (.dsb 正式归档)      │
│                     wtpy 在线策略 ◀──────┤                  │
│                                          │                  │
│          ├────────── wtpy 回测引擎 ◀─────┘                  │
│          │                                                  │
│       市场观察采集 & 证券目录刷新                             │
│                                                             │
│          观衡与策略宿主机（Windows x64 / 后续支持 Linux）    │
└─────────────────────────────────────────────────────────────┘
```

| 模块 / 进程 | 所属管理器 / 责任方 | 说明 |
|---|---|---|
| QMT Agent 安装与配对、业务 Proxy、全推 Proxy | `QMT Proxy Manager` | 守护 SHM ↔ gRPC 网关进程 |
| 本地仿真券商（`local_paper` ↔ `qmt_counter` 双账本切换与重置） | `QMT Proxy Manager` | Proxy 内部双账本路由与代际隔离 |
| 客户端证书签发、轮换、吊销、读写授权（`writes_enabled`） | `QMT Proxy Manager` | CA 私钥唯一持有者 |
| `QuoteFactory` 与盘后核对、DSB 归档调度 | `Guanheng Manager` | 通过包装进程与 OS 生命周期保护持有单 Writer 锁 |
| 观衡 Web 服务（含行情直查与账户直查） | `Guanheng Manager` | [app.py](../apps/guanheng/guanheng_app/app.py) 共用业务只读 gRPC 连接 |
| `WtMonSvr`（WT 监控网关） | `Guanheng Manager` | 替代 `start-wt-monitor.cmd` 命令行窗口 |
| 在线策略进程 | `WtMonSvr / WatchDog` | **唯一启停控制者**，`Guanheng Manager` 不直接拉起策略 |
| 回测任务子进程 | 观衡 Web 任务管理 | 页面发起并持久化任务状态 |
| 市场观察采集（`guanheng-observation --daemon`）与目录刷新 | `Guanheng Manager` | 与观衡共享观察目录和证券目录路径 |
| 独立账户采集常驻进程 | **已取消** | [account_monitor.py](../src/QmtAdapters/examples/account_monitor.py) 与 `readonly_observer_cmd` 仅供离线诊断 |

---

## 二、核心交易安全与上游协议契约（冻结接口前定稿）

### 2.1 交易身份五元组与跨路由 / 跨账本强制隔离

切换路由、重新配对或重置仿真账本都会改变策略实际操作的账户；仅有证书可写标志和策略 `enable_execution` 不足以表达操作员同意在哪个账户环境下执行交易。**强制规则：在线策略运行期间不得自动跨交易路由、跨账户绑定或跨仿真账本继续执行交易。**

**统一启动确认身份五元组**（用户确认启动在线策略时固化，由启动层、C++ [LiveTrader.cpp](../src/QmtAdapters/trader/LiveTrader.cpp)、[TradeState.h](../src/QmtAdapters/trader/TradeState.h)、八 ETF [online_account.py](../strategies/strategy_v1_wtpy/online_account.py) 与 [run.py](../strategies/strategy_v1_wtpy/run.py) 及 WT `generated/` 恢复记录共同核验；策略自身算法无需感知环境分支）：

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

#### 管理器与 Web 的内部调用

首版由 Guanheng Manager 代做策略预检。Web 仅使用业务只读连接。管理器的预检代码只允许查询已登记连接的 `GetRuntimeInfo`。策略执行仍由 WatchDog 启动，管理器不提供通用命令执行、交易请求转发或代签接口。同一系统用户部署时沿用本节的权限边界说明。

| 调用方向 | 允许的内部接口 | 授权范围 |
| --- | --- | --- |
| Web → Guanheng Manager | `POST /internal/strategy-preflight` | 只读核验已登记组、策略、版本和配置，不能指定任意文件、证书或地址 |
| Guanheng Manager → Web | `GET /internal/activity`、`PUT /internal/drain/{id}`、`DELETE /internal/drain/{id}` | 查询活动摘要、暂停或恢复新任务准入，不能授权发单 |

内部接口只走本机环回连接，校验目标 Host、请求方法和服务身份。每个受管部署按方向生成独立的高熵随机令牌，保存在限制访问的本机私有状态文件，按方向和接口授权。请求通过 Authorization 头携带令牌，接收方使用常量时间比对。拒绝浏览器来源的内部请求，浏览器票据和会话不能替代服务身份。令牌不写入普通配置、命令行、URL、日志和导出包。管理器重启先恢复现有服务身份。轮换内部服务令牌前先按完整退出流程停妥两端，确认无残留进程后重新生成，不做在线热轮换。身份失效时保留暂停状态并提示重新建立服务连接。

**预检分两次完成。** 首次由 Web 提交策略组、策略 ID、版本、配置版本和有效参数摘要。管理器自行解析受信清单、策略部署与执行开关，核验策略证书对应的来源、路由、授权和提交状态。只返回 `preflight_id`、期限、脱敏目标、执行模式和阻断原因。预检编号短期有效，管理器重启后未确认的预检失效。

确认时 Web 附原编号、操作编号及本次运行编号，管理器重新核对原摘要、受管配置、策略部署与实时身份。通过后将五元组和本次运行约束原子写入策略启动端只读的受管描述，Web 只收到运行编号、描述引用、摘要和恢复目录标识 `recovery_id`。同一确认只绑定一次运行，重复确认相同操作返回原引用，禁止替换既有运行目标。策略启动端核对运行编号、参数摘要、执行开关和实际连接，向 Trader 传递预期身份。任何变化都要求重新预览。预检不替代运行时对账或 Proxy 的命令校验。

Web 与策略发布端按同一版本、固定字段顺序编码第 2.1 节五元组，柜台路由的账本代固定为空。用其摘要作为内部归属引用，原始字段不传给浏览器。引用只用于关联，不能充当授权。进程代用于缓存失效，不参与长期归属。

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

## 四、历史数据源模式、双序列复权与动态全推归档

### 4.1 历史数据源显式模式与原价 / 前复权双序列规范

- **原价归档与复权因子**。QuoteFactory 与盘后补数都归档原价。采集调度在交易日盘前同步除权事件，发布 WT 的累计因子 JSON。原生 [WtDataReader](../src/WtDataStorage/WtDataReader.cpp#L1324) 和 [HisDataReplayer](../src/WtBtCore/HisDataReplayer.cpp#L4322) 根据证券代码后缀计算复权价格。
- **八 ETF 双序列**。策略继续通过 `stra_get_bars` 读取原价与前复权，按最近已收盘交易日的原价归一。510300 跨除权日的在线和回测结果均与 QMT 对账通过后，启用凭证才生效。在线 Reader 优先查询业务 Proxy 并按标签回退到本地原价，合并后统一复权。回测从本地 DSB 读取原价，用固定因子计算前复权。缺数时在线跳过受影响的决策，回测报错。历史补数由盘后归档任务负责。 [盘前同步与验收](qmt-market-collection.md#复权因子同步)
- **策略数据源**。正式策略使用 `wt_local`。示例回测用显式声明的样本配置。

```json
{
  "market_data": {
    "mode": "wt_local",
    "storage_root": "D:/market-data",
    "adjustment": "none",
    "allow_sample_data": false,
    "require_complete": true,
    "archive_tick": false,
    "archive_min1": true,
    "archive_min5": true,
    "archive_day": true
  }
}
```

| 数据源模式 | 适用场景与校验约束 |
|---|---|
| `wt_local` | 在线 CTA 首次取线优先查 QMT，本地 `storage_root` 补同标签缺口。正式 CTA 回测先读本地归档，配置 QMT 客户端后按缺口补数，仍需完整日历与合约资料 |
| `sample_csv` | **仅限明确选择示例演示回测时使用**（如 [CTA 示例](../strategies/wtpy_demos/cta/configbt.yaml)、[HFT 示例](../strategies/wtpy_demos/hft/configbt.yaml)）；**正式策略与实盘环境严禁自动回退到示例 CSV** |

未开启 `archive_tick: true` 时，界面与配置校验**不声明**本地具备 HFT 全市场 Tick 回测能力。

### 4.2 动态全推规则、按日固化的归档清单与统一交易日历

- **三层解耦全推订阅**：[agent/market.py](../src/QmtAdapters/agent/market.py#L302) 已具备沪深全市场订阅（`subscribe_whole_quote(['SH', 'SZ'])`），配对时只固定市场范围、沪深股票/ETF 类型规则与只读权限（**全推角色必须独立于当前订阅清单是否为空**）。`Guanheng Manager` 维护实际 `contracts.json`，全推 Proxy 合并下游订阅、校验权限并按实际订阅集合分发；继续保留全推通道历史查询接口的权限、时段与并发限制。
- **`ListInstruments` 与盘前按日固化清单**：在 [reference.proto](../proto/qmt/proxy/v1/reference.proto) 新增 `ListInstruments`（明确分页、目录版本、产品类型与上市时间），结合证券资料校验真实产品类型而非仅靠正则。**每个交易日盘前固定并持久化当日采集证券清单（首笔行情落盘前写入工作区），当日归档回执（`qmt-archive-YYYYMMDD.json`）严格引用该日清单版本**：
  - Proxy 支持盘中订阅增删。Writer 在首笔写入前冻结当日范围，盘中新增标的下一交易日纳入。记录已退市或尚未上市的标的，瞬时停牌标记不能证明全天停牌，未核实的缺口仍需补核；
  - **重跑历史某日补数时，只按该历史交易日固化的清单核对**，不会因为后续新股上市导致旧日归档报错。
- **全链路版本化交易日历**：[内置休市表](../src/QmtAdapters/proxy/readonly.example.json) 仅作初始覆盖。后续按[日历发布流程](qmt-market-collection.md)安装审核版本，重启 Proxy 后切换，SHM 握手配对保持不变。使用**单一版本化交易日历**同步覆盖：QMT Agent、QMT Proxy、本地仿真券商、`QuoteFactory`、盘后归档与 WT 策略/回测；明确维护方、来源校验、更新生效时点与回滚策略，日历覆盖未知时立即停止依赖该日期的操作并告警提示。

---

## 五、单 Writer 进程保护、服务守护、配置与跨机交接

### 5.1 单 Writer 包装进程 + OS 级生命周期保护

第一版**保持不修改 WT 原生 C++ 代码**，全推写入仅面向**受管启动入口及本地磁盘**生效（外部脱离管理器直跑不在保障范围内）：

- **Windows（挂起创建 + 独占 Job Object）**：
  1. 包装进程先占用工作区独占锁（`msvcrt.locking`）；
  2. 以 `CREATE_SUSPENDED` **挂起状态**创建 `QuoteFactory.exe` 子进程；
  3. 立即将其加入包装进程独占的 **Job Object**（配置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，显式关闭句柄继承防止被泄漏或意外继承导致最后一个 Job 句柄未关闭，参见 Microsoft Job Objects 生命周期规范），同时在锁内记录 `(PID, 进程创建时间, capture_generation)` 后再执行 `ResumeThread` 恢复子进程；
  4. 停止时写 `quotefactory.stop` 并发送 `CTRL_BREAK_EVENT` 等待写盘，超时关闭 Job / 强杀进程树；目录锁释放后仍须结合 PID 与创建时间核认旧 Writer 确已退出，才允许重新启动。
- **Linux（跨 `exec` 继承锁 + 身份复核）**：由启动器打开工作区锁文件并允许跨 `exec` 继承给原生 `QuoteFactory` 进程持续持有，配合 `start_new_session` 进程组、父进程身份复核与 `prctl(PR_SET_PDEATHSIG)` 作为补充；异常强杀后标记当期捕获缺口并触发校验恢复。
- 采集服务启动及跨日时核对本地与全推 Proxy 的交易日历。按上海时间 08:00 起冻结当日证券清单，09:00 至 15:00 期间条件满足时优先启动 Writer。上个交易日的归档和因子按已有进度分批恢复。盘中无 Tick 的计时分别从 09:30、13:00 开始。盘后已到归档时间、确认无活动 Writer 时，可按当天清单从全推 Proxy 核验 K 线。Tick 依赖原生 Writer 当天的采集记录。
- 以前交易日的手工补数可在盘中运行。重试进行中保留原回执，失败或未满足条件的日期不能阻塞其他日期。管理器与 Web 同时查看正式回执、重试进度和以往待补项。
- **全局归档锁与故障覆盖**：保留覆盖整个 `market-data/history` 根目录的全局归档锁（[collection_archive.py](../src/QmtAdapters/proxy/collection_archive.py#L161)），防止不同日期的 `publish_day` 并发改写同一只证券的跨日/日线 DSB。测试须覆盖包装进程在「创建前 / 挂起绑定前 / 登记前 / 恢复后 / 盘中写盘」五个故障点崩溃的场景。交易时段上游正常而长时间无数据时仅告警并标记缺口，排查订阅与心跳，严禁仅因无 Tick 强杀重启。

### 5.2 服务就绪判定、守护边界与完全退出策略

| 服务单元 | 业务就绪判定规则 | 异常 / 降级处理 |
|---|---|---|
| **上游业务 Proxy** | gRPC `GetRuntimeInfo` 可达且 `agent_ready == true`（若该连接带 `account` 节点则同步核对 `route_committed`） | 不可用时观衡仍可启动访问本地回测、自选与本地缓存 |
| **上游全推 Proxy** | gRPC `GetRuntimeInfo` 可达且 `agent_ready == true` | 未就绪时告警等待，不盲目重启 `QuoteFactory` |
| **`QuoteFactory`** | 包装进程 & 原生 Writer 存活；盘中校验心跳与捕获状态，休市标「等待开市」 | 周末、节假日或午休无 Tick 不重启 |
| **观衡 Web** | 本地 HTTP `/health` 返回 `200`，回测任务状态落盘，重启后恢复 | 异常退出由 Guardian 持续指数退避重试，最长间隔 5 分钟 |
| **`WtMonSvr`** | 监听端口存活且登录查询策略组成功；**恢复拉起后先核对存量策略与登记，状态未知时禁止重发启动** | `Guanheng Manager` 绝不直接拉起或守护在线策略 |

Web 持久化每次启动的独立运行编号和描述摘要，WatchDog 登记引用该描述。策略运行端独立更新心跳和已确认的委托归属。管理器仅消费运行摘要，重新接管前核对 WatchDog 登记、PID 与创建时间、运行编号和心跳。执行证据不完整时显示待核实，禁止以最近一次登记推断当前运行。详见[Web 设计第四节](guanheng-web-design.md#四在线策略从预览到退出)。

Guardian 持久化各受管进程的自动启动意图、连续失败次数和下次重试时间。进程持续健康后重置失败次数，手工停止后取消自动重试。

**完全退出管理器规则**。关闭窗口时保留托盘。右键托盘选择「退出」后，Windows 弹出「确定 / 取消」。取消不改变任务准入或服务状态。确定后按下表核对，全部基础服务停止后退出，保留 QMT 和 QMT Proxy。控制台可单独停止基础服务。

| 当前活动任务状态 | 完全退出管理器处理策略 |
|---|---|
| 无任何活动任务 | 按逆序优雅停止基础服务并退出 |
| 存在运行中在线策略 | 提醒用户在观衡 Web 中停止策略，核实停止后再退出 |
| 存在运行中回测任务 | 提示等待或明确取消。由 Web 核实 worker、引擎及后代已退出，未核实前保留服务 |
| 正在执行盘后归档 | 提示等待归档完成后重试 |
| 本机受管 `WtMonSvr` 未配置登录 | 只读核实运行配置与当前配置均未登记策略，且本机登记库的策略组和调度表均为空，方可按无策略处理 |
| `WtMonSvr` 失联 / 无法确认策略状态 | **显式提示「策略运行状态未知」，禁止当作已停止静默退出** |
| 停止基础服务超时 | 保留进程与诊断日志，明确提示未停止的清单 |

#### 退出中断时的恢复

1. 管理器先持久化退出意图和唯一编号，再用同一编号调用 Web 暂停接口。Web 持久化后才返回清单。检查时继续核对 WatchDog 和归档，查询失败不能按零任务处理。
2. 管理器重启先读取 `GET /internal/activity` 的 `active_drain_id`、`drain_started_at` 和完整性。与已保存退出意图一致时重新核对活动任务，继续退出前重新确认涉及停止或取消的操作。暂停请求若丢失，可按原编号重发。
3. 用户放弃退出或已确认无继续退出意图时，管理器用查询到的当前编号显式解除暂停并核对结果。编号冲突、意图不明或双方失联时提示人工核实，不按超时自动解冻。Web 重启先恢复暂停状态。正常退出后，下次启动先核对上次退出完成记录，再按原编号解除残留暂停。
4. 状态查询、停止与取消任务在暂停期间仍可用。活动清单覆盖已受理未执行的操作和待核实的任务。回测恢复与半成品处理按[Web 设计第六节](guanheng-web-design.md#六从回测到在线运行)执行。

### 5.3 配置唯一真相源（SSOT）、版本化发布与跨机采集交接

- **SSOT 与权限三层隔离**：
  - `Guanheng Manager` 数据库（`guanheng-manager.sqlite3`）仅拥有基础服务端口、托管启停、上游连接索引与公共 `market_data` 目录，并将共享路径**独立写入受管配置文件**交由策略启动入口合并（明确显式覆盖优先级和冲突报错），**绝不改写各策略自管的 `strategy.json` 与 `enable_execution` 执行开关**；
  - 数据库更新与多份派生运行配置（`guanheng.local.json`、`collection.json`、`native_wt_monitor_config`）使用**统一配置版本号**原子发布，任一步写盘失败执行逆序回滚；
  - 在 `guanheng.local.json` 同版本发布 `collection_enabled`、`archive_receipts_dir`、`runs_root`、`market_data_config` 和 `backtest_archive_root`。回测和在线入口共用这一版行情配置。回测归档根目录默认取工程的 `build/backtests`，允许按部署覆盖。回执目录指向 [publish_day](../src/QmtAdapters/proxy/collection_archive.py) 发布 `qmt-archive-YYYYMMDD.json` 的目录，Web 仅读取回执。未配置时允许路径为空。按实际数据源判断影响，直查 QMT 的任务不因本地 DSB 缺口告警。
  - `runs_root` 默认位于 `build/guanheng-manager/runs`，按运行编号区分管理器写入的预期身份、策略写入的状态和委托归属文件。Web 仅读取授权范围内的公开状态和归属，管理器持久化退出意图与服务身份时使用私有状态目录，均不导出。
  - 沿用 [native_wt_monitor.py](../apps/guanheng/guanheng_app/native_wt_monitor.py#L165) 的 `allow_group_control`，严格隔离 **查看策略状态 / 启停策略组 / 策略代理下单** 三层权限，观衡 Web 与 `QuoteFactory` 始终只使用各自独立的只读凭据。
- **跨管理器 / 跨机采集交接五步流程**：
  1. 在旧端（当前 `QMT Proxy Manager`）停止旧采集与自启任务（**停用登记本身不代表进程已退出**，须实核原工作区独占锁与原生 `QuoteFactory` PID 均已退出）；
  2. 将现有 `work`、`history`、按日固化清单及历史 `qmt-archive-*.json` 回执迁移至新 `Guanheng Manager` 宿主目录；
  3. 核对最后已归档交易日与工作区状态一致；
  4. 前置机保留纯粹的「全推 Proxy + 动态全推 Agent + 证书授权」，**移除前置机上的 `QuoteFactory` 启停、采集守护、存储设置、补跑入口与 WT 原生二进制依赖**，安全清理或迁移旧版 `collection_configs` 数据表；
  5. 在 `Guanheng Manager` 激活新采集服务并核验接续写盘正常。

---

## 六、跨平台三级支持与七分组界面信息架构

### 6.1 跨平台三级支持与兼容性清单

| 平台 | 当前定位与验证要求 |
|---|---|
| **Windows x64** | **主交付平台**：完整部署、桌面托盘与 Edge `--app`、C++ 插件与 `QuoteFactory` 构建、实盘只读与隔离仿真全链路验收 |
| **Linux x64** | **目标后端平台**：Python 管理与协议逻辑编码期原生兼容；**后续开启 Linux 原生构建部署前必须专项核验下述 7 项** |
| **macOS** | **开发与回归平台**：管理器后端、离线 Web UI 与 Python mock 集成测试验证 |

- **Python 阶段必须遵循的 4 项编码规范**（参考 [collection.py](../src/QmtAdapters/manager/collection.py#L146-L181) 与 [CMakeLists.txt](../src/QmtAdapters/CMakeLists.txt#L54-L81)）：① 二进制解析按平台区分 `.exe`/`*.dll` vs 无后缀/`lib*.so`；② 进程组停止按平台区分 `CREATE_NEW_PROCESS_GROUP` + `CTRL_BREAK_EVENT` vs `start_new_session` + `killpg(SIGTERM/SIGKILL)`；③ 文件锁统一 `msvcrt.locking` / `fcntl.flock` 且全用 `pathlib.Path`；④ 状态与桌面集成区分 Windows `%LOCALAPPDATA%` + [tray.py](../src/QmtAdapters/manager/tray.py) vs Linux `$XDG_STATE_HOME` + `--headless` / `systemd`。
- **开启 Linux 原生部署前的 7 项必测项**：① C++ ABI 兼容；② `.so` `LD_LIBRARY_PATH` / RPATH；③ 原生 `Writer` 收到 `SIGTERM` 刷盘行为；④ `fcntl.flock`、`mmap` 与 `os.replace` 替换 DSB；⑤ `start_new_session` 进程树无孤儿泄漏；⑥ 原生与 Python 严格锁定 `Asia/Shanghai` 时区；⑦ `wtpy` 内置 `.so` 与自编插件符号兼容。

### 6.2 `Guanheng Manager` 七分组界面导航与职责分工

具体策略参数编辑、策略组启停按钮、回测发起与账户资金持仓明细**统一留在观衡 Web 业务页面内**，`Guanheng Manager` 自身七分组如下：

```text
Guanheng Manager
├── 运行总览       ── 受管基础服务矩阵 · 上游网关与路由状态 · 采集概要 · 一键启停基础服务
├── 上游网关连接   ── 业务只读 / 全推只读 / 策略交易三组独立凭据 · CSR 生成与导入 · GetRuntimeInfo 探测
├── 观衡服务       ── guanheng-console（/health 与端口）· 市场观察采集守护 · 证券基础资料更新
├── 行情采集       ── QuoteFactory（单 Writer 守护）· 存储配置 · 盘后按日归档 · 缺失明细与补数重试
├── WT 策略服务    ── WtMonSvr（allow_group_control 检查）· 策略部署目录 · 在线/回测解释器 · market_data
├── 日志与诊断     ── 各基础服务日志流 · 诊断包 · 离线账户脚本仅供命令行排障提示
└── 系统设置       ── 开机自启 · Guardian 退避配置 · 浅/暗/跟随系统皮肤 · 配置导入导出（含版本校验）
```

---

## 七、分阶段交付顺序与异常场景验收矩阵

### 7.1 分阶段开发与准出条件

每个阶段同时验收[观衡 Web 设计第七节](guanheng-web-design.md#七联合验收)的对应行。第 1 阶段共同确定运行状态、账户身份、策略预览、活动任务和退出接口。第 3 阶段管理器完全退出前，先暂停 Web 接收新策略启动与回测，核对活动清单后再按第 5.2 节处理。取消退出时恢复接收请求。 同一阶段还须覆盖 Web 设计第七节的专项回归，尤其是管理器与 Web 分别重启、重放旧成交、跨日单项超时和双层回测取消。

| 阶段 | 开发内容 | 准出验收条件 |
|---|---|---|
| **1. 冻结契约** | 冻结交易五元组身份、SSOT 配置表、服务就绪条件、Guardian vs WatchDog 边界、`market_data` 口径、`GetRuntimeInfo` 与 `ListInstruments` Proto 定义 | 协议、配置 Schema 与权限字段定稿，无双向写盘冲突 |
| **2A. 公共协议与接入** | 解除 `server.py` 对 `pair/sdk` 优先依赖，改用公共协议桩；实现 `GetRuntimeInfo`（含授权裁剪与非阻塞过载保护）；落地 CSR 签发、4 文件导出与 `client.id` 兼容派生 | 协议桩解耦、跨版本兼容、CSR、撤权即时生效、时钟偏差估算及过载拒绝测试通过；旧无约束写客户端无法绕过新拦截 |
| **2B. Agent 与资料滚动** | 改造全推 Agent 为规则校验；落地 `ListInstruments` 与全链路版本化滚动交易日历（覆盖 Agent / Proxy / `paper.py` / 采集 / 策略）；完成一次性 Agent 模型升级 | 新股/新 ETF 上市、停牌识别、跨 2027 年日切与归档、历史日重跑及断流测试全部通过 |
| **3. 应用托管与直查** | 实现 `Guanheng Manager` 底座并托管观衡 Web、`WtMonSvr` 与市场观察（`2A` 完成后即可并行启动）；实现 `3s/10s` SWR 账户直查、五元组身份核验及前端轻量路由刷新协同；取消独立账户采集进程 | 消除 CMD 黑框；账户跨代、无游标对账后迟到旧请求、账本重置、`WtMonSvr` 崩溃恢复与观衡重启回测状态恢复均有自动化用例通过 |
| **4. 行情交接与单 Writer** | 迁入 `QuoteFactory` 与按交易日范围的 DSB 归档；落地 `CREATE_SUSPENDED` + Job Object 与跨管理器采集权交接；清理前置机多余采集入口与原生依赖 | 5 个启动故障点注入均无双写；断电/强杀续跑不覆盖已有正式数据 |
| **5. 公共历史数据源** | 联调 CTA/HFT 与八 ETF 对 `market_data` 模式、`none` + `front_ratio` 双序列与缺数显式失败的处理 | 双序列结果核对一致，缺失场景严格报错、正式环境不回退示例 CSV |
| **6. 全链路与异机验收** | 完成 Windows 单机与双机跨网联调、异常矩阵回归；**真实 QMT 默认以只读方式验收行情与快照，下单与撤单测试使用隔离本地仿真环境，实盘下单须另行独立授权**；Linux 原生编译与运行在后续启用时单独专项验证 | 7.2 节全部 15 项异常与边界场景通过自动化与实机验收 |

### 7.2 异常与边界场景验收矩阵

| # | 测试 / 故障注入场景 | 预期系统行为与验收标准 |
|---|---|---|
| 1 | 未启动 QMT 终端 | 观衡正常打开，支持查看本地回测报告、自选股与已有观察库 |
| 2 | 未启动业务 Proxy | 行情与账户明确不可用，观衡其他本地页面与功能正常 |
| 3 | 未启动全推 Proxy | 在线策略运行与观衡业务行情查询均不受影响 |
| 4 | QMT Agent 断开后重新握手 | SHM 通道与 `GetRuntimeInfo` 状态自动恢复就绪 |
| 5 | `WtMonSvr` 监控服务崩溃 | Guardian 拉起 `WtMonSvr` 并先核对存量策略状态，绝不重复启动运行中的策略 |
| 6 | `QuoteFactory` 包装进程在启动各阶段崩溃 | OS Job Object / 继承锁确保原生 `QuoteFactory` 同步终止，绝不产生第二个 Writer |
| 7 | 盘后归档过程中意外断电 / 中断 | 全局归档锁释放后重启，按当日固化清单从上次持久化进度接续发布 |
| 8 | A 股新股或新 ETF 上市 | 仅更新 `Guanheng Manager` `contracts.json` 即可增量采集，无需重配对或重装 Agent |
| 9 | 历史交易日归档重新执行 | 严格引用该历史日当时固化的证券清单，不受之后新上市标的干扰 |
| 10 | 撤销或变更客户端证书权限 | 服务端实时鉴权，`GetRuntimeInfo` 与后续 RPC 立即按新权限拦截或降级 |
| 11 | 本地仿真切换为 QMT 柜台（或重置仿真账本） | 原在线策略立即停止交易写入、拒绝旧账本记忆；前端账户缓存立刻清零作废 |
| 12 | QMT 柜台查询超时或慢分页拥堵 | 行情与本地页面仍可使用，非阻塞准入控制保护 `GetRuntimeInfo` 与撤单通道可探测 |
| 13 | 跨年运行（2026-12 → 2027-01） | 版本化日历覆盖到位，本地仿真日切、行情查询、全推采集与归档均正常 |
| 14 | 本地历史不足且 Proxy 离线 | 明确报错数据不足，正式策略与正式回测绝不自动使用示例 CSV 兜底 |
| 15 | 两个管理器分机跨网部署 | 全链路通过 CSR 凭据、4 文件配置与 gRPC 完成认证与路由识别，无需互访对方私有目录 |
