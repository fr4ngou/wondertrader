# 开发、发布与代码评审规范

本文档定义观衡与 WonderTrader 工程的日常开发流程、部署发布顺序、代码评审必查原则以及多轮协同评审共识机制。所有新功能、重构和缺陷修复在提交合并前均须对照本规范核验。

---

## 一、开发流程

1. **分支与基线**
   - 从最新 `origin/master` 拉出独立功能或修复分支，不在 `master` 上直接提交未评审改动。
   - 动手前先通过[文档总入口](README.md)与[系统模块与源码索引](extension-modules.md)确认模块职责、协议边界和现有共用实现，避免重复造轮子。
2. **契约与配置优先**
   - 涉及跨进程协议、配置字段或状态机的改动，先更新对应设计文档或 proto 定义，再同步实现。
   - 严禁把部署路径、端口、策略 ID、账户信息等硬编码进通用业务逻辑；需要随环境变化的值统一收敛到配置项或清单。
3. **本地验证**
   - **后端（观衡与管理器）**：
     ```powershell
     .\build\guanheng\.venv\Scripts\python.exe -m pytest tests/integration/guanheng tests/integration/guanheng_manager
     ```
   - **策略宿主与 WT 回测（wtpy 环境）**：
     ```powershell
     .\build\wtpy\Scripts\python.exe -m pytest tests/integration/qmt_cpp_adapters/test_strategy_allocation.py tests/integration/qmt_cpp_adapters/test_paper_broker.py tests/integration/qmt_cpp_adapters/test_joint_backtest.py
     .\build\wtpy\Scripts\python.exe -IB .\tests\integration\qmt_cpp_adapters\wtpy_local_history.py
     .\build\wtpy\Scripts\python.exe -I -B .\tests\integration\qmt_cpp_adapters\wtpy_bt_range_history.py --native
     ```
   - **前端（观衡控制台）**：在 `apps/guanheng/console` 目录执行 `npm test -- --run` 与 `npm run build`。
   - **离线全量自检**：`.\scripts\build.cmd check`（覆盖 ABI 校验、管理器、观衡配置、CTA/HFT 样本回测及 mock Parser/Trader/history）。
   - **安全边界**：自动化测试与 CI 严禁连接真实 QMT 写交易账户；交易验证仅在本地隔离仿真或 mock 环境中执行。
4. **文档同步**
   - 新增或调整模块、接口、配置项、启动方式时，同步更新[系统模块与源码索引](extension-modules.md)、[操作手册](../apps/guanheng_manager/README.md)及对应专题设计文档。

---

## 二、部署与发布流程

1. **前置条件**
   - Windows x64，CPython 3.12 x64（如使用非系统默认解释器，设置环境变量 `QMT_MANAGER_PYTHON`），构建原生组件需安装 Visual Studio 2022 或更新的 C++ Build Tools（桌面 C++ 工作负载）；如需部署 Go（`wtgo`）策略，另需安装 Go 1.25+ 与 MinGW-w64（`gcc`，不支持 MSVC `cl.exe`）。
   - 升级 ABI 或原生运行包前，保留上一版匹配的 Wheel、`build/wt-native/runtime` 和 `manifest.json` 以便整套回退。
2. **安全停机顺序（不得跳过）**
   1. **在线策略**：通过观衡或向运行目录原子写入 `stop-request.json` 触发两阶段排空停机，确认 `stop_ready` 与进程退出。
   2. **基础服务**：停止 `collection`（采集/QuoteFactory）、`observation`（市场观察）、`wt_monitor`（WtMonSvr）。
   3. **Guanheng Server 与启动器**：先停 Server，再从托盘退出启动器。
   4. **QMT Proxy（仅在更新 Proxy 或 proto/Agent 时）**：停止各 `qmt_proxy.py` 实例及 `qmt_manager.py`（注意先确认其 Guardian 子进程已退出），**不要强杀 `miniquote.exe`（QMT 终端）**。
   5. 确认无任何进程占用 `build/wtpy`、`build/guanheng`、`build/wt-native` 或 `build/qmt-proxy-manager` 中的文件或 DLL。
3. **拉取、构建与离线验收**
   ```powershell
   git pull --ff-only origin master
   .\scripts\setup.cmd        # 依赖、前端包或 proto 有变动时必跑
   .\scripts\build.cmd        # 全量构建 qmt-proxy、native、guanheng 并初始化配置（已装 Go/MinGW 时含 wtgo）
   .\scripts\build.cmd check  # 离线核验 ABI、配置、样本回测与 mock 通道（已构建 wtgo 时含 abi-check）
   ```
   - 仅更新观衡前后端且 ABI 与原生包未变化时，可执行 `.\scripts\build.cmd guanheng`。
   - 仅更新 Go 策略时，先停止运行中的 `wtgo` 策略，再执行 `.\scripts\build.cmd wtgo`（原子更新 `build/wtgo/wtgo.exe` 与 `manifest.json` 并通过 `abi-check`），完成后重启对应策略（见[Go 策略开发与观衡接入](go-strategy-guide.md)）。
   - 涉及 `wtpy_abi_revision` 变更时，原生动态库、QMT 插件与工程版 wtpy 必须成套重建并核对 `build/wt-native/runtime/manifest.json`。
4. **拉起服务与健康检查**
   - 如更新了 QMT Proxy，先启动 `.\scripts\start-qmt-proxy.cmd`，并在涉及 proto/Agent 升级时，按[QMT 接入说明](qmt-setup.md)在管理器中对业务与全推实例执行「原地更新配对 / 安装更新 QMT Agent」，再回到 QMT 终端重新运行对应模型确认握手。
   - 启动 `.\scripts\start-guanheng.cmd` 拉起启动器与 Guanheng Server。
   - 检查本机监听端口与响应：`http://127.0.0.1:18120/` 返回 HTTP 200，受鉴权保护的 `http://127.0.0.1:18120/health` 未登录返回 HTTP 401。
   - 核对自启基础服务（`observation`、`wt_monitor`、`collection`）状态正常；**实盘在线策略不随发版自动盲目拉起**，须人工预览并确认交易路由、持仓与未决委托后启动。
5. **回滚原则**
   - 若构建或验收失败，保留原运行目录与旧配置快照，不覆盖已确认可用的二进制与账本文件；涉及账本或恢复目录的改动，回滚前先核实无在途委托。

---

## 三、代码评审原则（10 项必查清单）

每次代码评审必须逐项检查以下 10 条原则，并将结论与发现记录在评审意见中：

1. **模块职责与文档**：每个模块是干什么的、主要功能是什么，文档有没有写清楚。
2. **模块边界**：每个模块是否各司其职，没有越界做不该做的事，也没有和其他模块功能重合。
3. **低耦合与去重**：模块间耦合是否较少，不会把同一个功能在两个模块里重复实现。
4. **硬编码与配置化**：硬编码是否较少，有没有一次性代码，主要配置和路径依赖是否做成了配置项。
5. **master 功能完整性**：master 原有的功能是否都已实现，有没有功能缺失。
6. **部署/发布/开发文档**：如何部署、发布流程、开发流程是否都写清楚。
7. **数据更新闭环**：日常行情数据更新、观衡数据更新是否闭环，有没有补数据功能、会不会定期补数据。
8. **鲁棒性与重试**：非关键路径上的失败会不会影响系统整体鲁棒性甚至把整个系统打停；关键路径上的错误有没有加重试。
9. **结构体注释**：结构体的注释是否充足（Python `dataclass` / Pydantic `BaseModel` / `TypedDict`、TypeScript `interface` / `type`、C++ `struct` / `class` 的用途与关键字段语义注释）。
10. **实现合理性与疑点**：实现上还有没有其他不合理或不确定需要讨论的地方。

### 评审问题分级

- **P0（阻断）**：数据损坏/账本对账失败、权限或交易安全漏洞、服务崩溃或无法启动、明确的功能回归或核心需求缺失。
- **P1（重要）**：模块边界越界/重复实现、非关键路径故障拖垮主流程、关键路径缺少重试/幂等、严重硬编码、缺失关键测试或核心验收项。
- **P2（建议）**：注释不足、文档表述待完善、轻微可维护性改进、命名或交互细节优化。

---

## 四、多轮协同评审与共识流程

当由开发 Agent 与评审 Agent（或两名工程师）协作完成开发与评审时，严格执行以下闭环：

1. **先评审、再共识、后修改**：每轮评审完成后，先输出按 `P0`/`P1`/`P2` 分级、带明确文件与行号证据的评审清单；实现方在不改代码的前提下逐条回复 **同意 / 部分同意 / 不同意** 及技术理由，双方达成一致后形成《本轮已达成共识的修改清单》。
2. **仅执行已达成共识的修改**：修改轮严格按照共识清单实施，并补齐或重跑受影响的单元测试、集成测试和构建检查。
3. **轮次上限不超过 3 轮**：
   - 第 1 轮：全量评审（功能验收 + 10 项必查原则 + 测试与构建结果）。
   - 第 2 轮：复核第 1 轮修改及增量 diff，收敛遗留问题。
   - 第 3 轮（最多）：最终验收复核；若前序轮次已无 `P0`/`P1` 问题且测试全绿，立即提前结束。
   - 若第 3 轮结束仍存在未决分歧或阻断问题，须停止自动修改并汇总利弊提交人工决策。
