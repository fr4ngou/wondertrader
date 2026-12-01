# 本地持续集成契约

类型：开发与集成规格。入口脚本为 `scripts/local_ci.py`，配置清单为 `config/local-ci.json`，将当前源码指纹、`master` 基线与阶段结果绑定写入受控输出目录中的 `RESULT.json`。

## 检查档位

1. **`documentation`**：运行 `python -B scripts/project.py check`（当改动全部为 `.md` 时默认仅跑此档）。
2. **`software`**：运行文档检查 + 已登记软件回归集合（覆盖 `tests/local_ci`、`tests/integration/app_console`、`tests/integration/wt_runtime`、`tests/integration/wt_observer`、`tests/tools/test_project_documents.py` 等）。
3. **`execution`**：当改动触及 C++ 源码、CMake、`connectors/qmt_shm/`、`config/execution-product-build.json` 或执行相关测试时自动追加，重新编译标准交易插件并运行共享内存隔离全链路测试。

详情命令见 [本地 CI 手册](../runbooks/local-ci.md)。
