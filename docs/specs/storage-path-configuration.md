# 存储路径配置与恢复契约

类型：功能规格。由统一受控配置提供全部物理路径，禁止在源码、维护脚本或测试主路径硬编码本机盘符、个人目录或依赖当前工作目录的相对写入路径。决策依据见 [ADR-0036](../architecture/adr/0036-storage-path-configuration.md)。

## 配置入口与固定字段

- **`GUANHENG_STORAGE_CONFIG`**：指向唯一部署路径配置文件（JSON），由 `scripts/storage.py` 解析与校验并注入下游进程，覆盖以下顶层根与子目录契约：
  - `market_root`：正式行情与基础资料根（日线、分钟历史、实时落盘、来源原始文件；永久保护）。
  - `ledger_root`：金融与运行时状态根（永久保护，切盘须停机核账），固定子目录为 `allocation`（策略分账）、`native`（组合/策略/用户状态 `stradata`/`userdata`/`outputs`）、`qmt`（通信 Journal）、`runtime-control`、`trade-control`、`execution-control`。
  - `work_root`：可重建临时工作与构建根，固定分区为 `development/<task-id>/`、`tests/<task-id>/`、`build/<task-id>/`、`research/<topic>/<experiment>/`、`cache/<tool>/`（单段标识校验，禁止路径穿越）。
  - `runtime_root` 与 `runtime.adopted_components`：运行入口、服务控制根（`runtime.control`）及既有独立接入组件的显式路径声明（`hpr`/`security_reference`/`collector`/`quotes`/`daily_history`/`analysis_window`/`trade` 等各自 `control_root`/`pair_directory`/`auxiliary_directory`）。
- **`WT_BUILD_ROOT`**：覆盖构建工具链（如 `scripts/execution_product.py`）的外部构建输出根目录；当前单机默认部署约定由受控配置指向 E 盘（代码/行情/运行资产）与 D 盘（账本与构建默认回落根目录）。换根前须更新显式配置并完成对应卷/盘符一致性检查。

## 启动准入与跨盘保护

1. **启动期严格校验**：必需字段缺失、跨类型路径冲突（如把金融账本指向 `work_root`）或读写租约冲突时，在初始化阶段拒绝启动并保留现场；清理工具禁止仅按扩展名删除正式目录文件或正在使用的 SQLite WAL/SHM。
2. **跨盘切换隔离**：迁移或更换 `ledger_root` 前，必须正常停止旧写入者、生成 SQLite 一致性备份并核对全部未完委托与文件摘要；严禁通过空库或复制运行中数据库强行启动。

## 停机与恢复顺序

系统冷启动或异常后恢复按以下确定顺序执行，操作细节见 [存储生命周期与恢复手册](../runbooks/storage-lifecycle.md)：

1. **停机顺序**：先正常停止观衡 Web 与观察调度器，再逆序停止 WonderTrader 执行与行情各角色（见生命周期手册），核实进程退出、SQLite 日志安全刷盘与未决委托停机水位。
2. **启动顺序**：先启动历史补齐与基础证券资料来源，再启动行情采集、报价与日线读取，最后启动交易执行、观察调度与观衡 Web。
3. **故障恢复底线**：保留原控制身份、未决委托命令标识与真实账户观察水位；禁止清空账本、重置资金基准、伪造正常退出证明或重发结果未知的旧委托。

## wtpy 回测与归档

源码工作区的 `scripts/storage.py backtest` 将策略参数送入 [wtpy 回测入口](../../strategies/README.md)，原生输出在研究分区的唯一实验目录中创建。`--formal` 使发布器在 `formal_reports_root` 中另建独立的完成归档。历史正式报告继续沿其收据读取。已安装旧发行以显式 `--binding` 和安装摘要运行时仍由该安装的隔离解释器校验其冻结请求、DLL 与子进程；配置分流不改写既有实例。命令见[存储操作手册](../runbooks/storage-lifecycle.md#从工作区运行-wtpy-回测)。
