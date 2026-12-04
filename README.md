# 观衡量化交易系统

面向研究、回测、模拟与实盘执行及只读观察的量化交易工作区，基于 WonderTrader 原生 C++ 行情/执行内核构建，配合 Python 受管运行时与观衡只读 Web 工作台运行。

## 核心设计原则

- **底层真实、外层容错隔离**：交易、持仓与资金事实严格保持精确（不伪造零持仓/零成本/假价格），同时按四级故障边界（旁路投影延迟、瞬态 I/O 超时、单证券/单参数拒绝、账户异常暂停开新仓）隔离异常，绝不因非核心故障拖垮交易主循环。
- **职责单一与环境解耦**：行情存储、多策略分账、交易通道插件与只读 Web 工作台各自独立运行；环境路径由配置文件或环境变量注入，不硬编码本机盘符或测试凭证。
- **单一文档真相源**：开发入口见 [AGENTS.md](AGENTS.md)，文档路由见 [docs/README.md](docs/README.md)，近期变更见 [变更记录](docs/CHANGELOG.md)。

## 仓库核心目录

| 目录 | 职责说明 | 模块文档 |
|---|---|---|
| `apps/wt_runtime/`、`apps/analysis_window_producer/` | 受管运行时控制代、多策略分账、恢复接账与分析窗口发布（`source_closures/` 最多保留 5 个正式历史版本） | [独立运行体宿主](docs/modules/wt-runtime-owner.md) |
| `strategies/` | wtpy 策略、共用信号与份额模型、回测入口及归档发布 | [策略目录与运行教程](strategies/README.md) |
| `apps/guanheng/` | FastAPI 只读后端（`guanheng_app`）与前端工作台（`console`） | [观衡平台](docs/modules/observer-platform.md) |
| `packages/`、`connectors/` | 全市场日线维护、分钟补齐分析与 QMT 命名共享内存连接器 | [行情与日线数据](docs/modules/market-data.md) |
| `src/`、`integrations/` | WonderTrader 原生框架、QMT 标准交易插件（`TraderQMT`）与执行宿主（`GuanhengExecution`） | [交易与执行接入](docs/modules/execution.md) |
| `scripts/`、`config/`、`tests/` | 构建、项目导航检查、本地 CI 编排与分级回归套件 | [构建手册](docs/runbooks/build.md)、[测试手册](docs/runbooks/testing.md) |

## 快速开始

```powershell
# 1. 查看项目导航、文档规范与当前任务焦点（Python 3.10+）
python -B scripts/project.py start

# 2. 运行文档结构、链接完整性与快照体积检查
python -B scripts/project.py check

# 3. 运行隔离本地 CI（文档 + 软件回归 + 适用执行链 E2E）
<CI_PYTHON> -B scripts/local_ci.py check --settings <LOCAL_CI_SETTINGS> --output <TEMP_OUTPUT_DIR>
```
