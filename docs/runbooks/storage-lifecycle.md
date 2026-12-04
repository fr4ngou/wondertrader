# 存储生命周期与系统恢复手册

类型：操作手册。整合正式数据保护、日常清理及系统冷启动/故障恢复顺序（契约正文见 [存储路径配置规格](../specs/storage-path-configuration.md)）。

## 正式数据保护与日常清理

1. **严格区分正式目录与工作区**：正式行情目录、金融状态与分账账本目录、观衡产品配置与自选目录永久保护；开发临时试验、编译缓存、CI 输出与已结清测试目录统一放在可重建工作区。
2. **定期清理安全闸**：每日自动维护任务清理临时目录前须重核目标路径引用、当前运行进程锁与目录联接关系；发现新引用、未知成员、活动任务或身份变化时立即停止该项清理。
3. **数据库文件整组保护**：SQLite 主库及其 `-wal`、`-shm`、`-journal` 与 `.owner` 文件归属同一写入所有者，禁止单独删除或跨卷拆散。

## 系统受控停机与恢复顺序

1. **停机顺序**：
   - 先正常关闭观衡 Web 服务，再停止市场观察更新调度器；
   - 再依次停止 WonderTrader 交易执行、全市场日线、日线批读、实时报价、行情采集、基础证券资料、历史补齐（与启动顺序严格逆序）；
   - 核实所有进程正常退出、关闭回执就绪、SQLite 已刷新且未决委托命令身份完整保留。
2. **恢复启动顺序**：
   - 先依次启动历史补齐、基础证券资料、行情采集、实时报价、日线批读与全市场日线服务；
   - 再启动交易执行宿主的恢复准入入口，核对账户持仓、资金、委托及分账连续性；
   - 最后恢复市场观察调度器与观衡 Web（默认监听 `127.0.0.1:18143`）。
3. **异常接管红线**：遇到停止状态未知、旧进程残留或文件摘要不一致时，先做一致性备份并沿控制身份查清原因，严禁清空账本或重发状态未知的历史委托。

## 从工作区运行 wtpy 回测

在需要沿统一布局分配输出时，从仓库根目录使用 `scripts/storage.py backtest`。下例 zsh 的历史环境、冻结数据和 Porter 按 [Mac 本地历史回测](../../strategies/strategy_v1_wtpy/macos-local-history.md) 准备。`STORAGE_CONFIG` 填本机已配置的存储 JSON 绝对路径。

```zsh
python3.11 -B scripts/storage.py --storage-config "$STORAGE_CONFIG" backtest \
  --python "$HISTORY_PY" --entry local-history --formal -- \
  --archive "$FROZEN" --wt-python "$WT_PY" --built-porter "$PORTER"
```

| `--entry` | `--python` 使用的环境 | 双连字符后传给策略的内容 |
|---|---|---|
| `local-history` | 本机历史服务 Python | 冻结目录、策略解释器和 Porter。Mac 缺省使用此入口。 |
| `qmt-history` | wtpy | 冻结目录、QMT 历史加载器、日志、Porter 和来源声明。Windows 缺省使用此入口。 |
| `cta` | wtpy | 单 ETF 或八 ETF 自定义配置、日期、日志、Porter、行情参数。单 ETF 正式归档还需初始本金。 |
| `original` | wtpy | 原版策略冻结输入、基础资料目录、日志和 Porter。 |

Windows 终端历史示例沿用[策略说明](../../strategies/strategy_v1_wtpy/README.md)中的变量。`$storageConfig` 填存储配置路径，`--dll-dir` 可重复，使用私有 wtpy 副本时在双连字符前加 `--site <目录>`。

```powershell
& $python -B scripts/storage.py --storage-config $storageConfig backtest --python $python --entry qmt-history --formal --dll-dir $sdk --dll-dir $deps -- --archive $archive --loader $loader --built-porter $dll --log $log --history-origin qmt_terminal
```

布局默认在研究分区按入口名和新运行 ID 组织原始结果；显式提供 `--topic <主题> --experiment <新的实验名>` 可指定研究子目录。`--formal` 同时向配置的正式归档根发布；省略时保留研究结果。两种方式均由布局指定 `--output`，正式运行也由布局指定 `--archive-root`。已有正式报告直接在观衡打开。旧安装自动化带 `--binding`、`--binding-sha256` 等原隔离参数的命令继续使用对应安装环境。
