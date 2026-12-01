# 测试与端到端验收手册

类型：测试操作手册。按改动影响分层执行单元测试、原生组件探测与隔离执行全链路，断言以可观测业务状态与真实进程退出码为准。

## 测试分层与典型入口

| 测试层级 | 目标范围 | 典型入口 |
|---|---|---|
| 文档与导航 | Markdown 索引、链接、快照预算、技能清单 | `python -B scripts/project.py check`、`pytest tests/tools/test_project_documents.py` |
| Python 软件回归 | 分账账本、执行恢复、行情窗口、观衡接口与读侧 | `pytest tests/local_ci tests/integration/app_console tests/integration/wt_runtime tests/integration/wt_observer` |
| 原生轮询与解析 | 行情超时、重连、单条坏快照跳过与恢复 | `tests/integration/qmt_polling_lifecycle/run.py` |
| 隔离执行全链路 | 真实执行宿主、`TraderQMTStandard.dll` 撤单复查与边界防御 | [标准交易链端到端验证](../../tests/integration/qmt_broker_context/README.md)、`scripts/local_ci_execution.py` |
| 上游单元测试 | WonderTrader 基础框架组件（GoogleTest） | [src/TestUnits/CMakeLists.txt](../../src/TestUnits/CMakeLists.txt) |

## 执行约束

- 涉及 SQLite 分账与执行目录的 `pytest` 须使用非 `C:` 盘且独占的 `--basetemp` 临时目录（例如 `--basetemp build/pytest-run`）。
- 隔离测试通过证明代码在合成替身或固定夹具下符合契约；实盘行情源、真实券商账户及交易日切换需通过实际环境独立核验。
