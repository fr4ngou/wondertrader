# 本地持续集成操作手册

类型：操作手册。`scripts/local_ci.py` 在本地统一编排检查、记录源码指纹、`master` 基线与阶段结果，所有验证通过后才可在取得用户明确授权时快进合并本地 `master`。

## 运行命令

```powershell
# 查看命令行帮助
python -B scripts/local_ci.py --help

# 在隔离 worktree 运行完整检查（配置写在仓库忽略的 .local-ci.json）
<CI_PYTHON> -B scripts/local_ci.py check --settings <LOCAL_CI_SETTINGS> --output <TEMP_OUTPUT_DIR>
```

- 按改动自动选择阶段：`documentation`（`project.py check`）、`software`（文档 + `pytest` 软件回归）、`execution`（追加编译标准交易插件并运行共享内存隔离全链路测试）。
- 输出目录应放在 `.gitignore` 已忽略的临时路径或仓库外部，防止污染源码快照；验证完成记录摘要后按 [产物清理](build.md#构建安装验证与测试产物清理) 删除临时目录。
- 未经用户针对本次具体范围明确同意，禁止在本地 CI 后擅自合入或改写 `master`。
