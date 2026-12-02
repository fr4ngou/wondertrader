# 构建与产物清理手册

类型：操作手册。覆盖仓库文档检查、原生 C++ 构建入口及临时测试/构建产物的清理规范。

## 常用构建与检查命令

```powershell
# 1. 文档路由与结构完整性检查（Python 3.10+ 标准库）
python -B scripts/project.py start
python -B scripts/project.py check

# 2. 原生核心检查与完整构建（Windows x64 MSVC + CMake + Ninja）
python -B scripts/native.py doctor
python -B scripts/native.py all --jobs 4
```

- 日常本地 CI（文档 + 软件回归 + 执行链 E2E）见 [本地 CI 手册](local-ci.md)。
- 外部临时构建根目录通过环境变量 `WT_BUILD_ROOT` 指定；依赖定义清单见 [native-dependencies.json](../../config/native-dependencies.json)。

## 构建安装验证与测试产物清理

每次构建、安装验证和测试的执行者必须在任务结束时清理自己生成的临时目录，包括 `--work`、CI `--output`、`build/pytest-*`、执行临时目录、解压测试包及临时虚拟环境。

1. **先核后删**：确认目标路径属于本次任务创建的临时叶目录，核实无在运行进程占用且未包含独有未转存证据或目录联接目标。
2. **转存必要收据**：先把后续追溯必需的源码摘要、`RESULT.json`、失败日志和回归报告转存到任务交付记录，再清理大体积构建缓存与中间文件。
3. **验证清理结果**：使用 `Remove-Item -LiteralPath <已核实临时目录> -Recurse`，清理后核对目标目录已消失，并与 [工作树收尾](../development/workflow.md#worktree收尾) 同步完成交接。
