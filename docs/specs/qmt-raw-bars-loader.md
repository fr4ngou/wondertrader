# WT 在线取线与本地历史

在线 CTA 和 HFT 使用 WT 自带的 Reader。策略不为缺线请求 QMT，不注册 Python 历史加载器，也不在同一个进程里切换到下一交易日。盘后正式归档单独通过全推 QMT Proxy 查询。

## 实盘和回测共用的历史规则

以行情根目录 `<storage_root>` 为基准。

| 路径 | 写入者 | 读取者 |
| --- | --- | --- |
| `history/rt/min1`、`history/rt/min5` | QuoteFactory 的 Writer | 在线 Reader |
| `history/his/min1`、`history/his/min5`、`history/his/day` | 观衡采集服务经 WtDtHelper 发布 | 在线 Reader 和回测 |
| `history/marker.ini` | QuoteFactory 的 Writer | 采集服务，用于判断收盘作业进度 |
| `work/market/his/ticks` | 仅启用 Tick 归档时由 Writer 暂存 | 采集服务 |
| `work/strategy-readers` | 策略宿主在打开映射前登记进程 | 观衡核对进程退出 |

Writer 的 `path` 和 Reader 的 `data.store.path` 都是 `<storage_root>/history`。原版 [WtDataReader](../../src/WtDataStorage/WtDataReader.cpp) 自带可选的 `his_path`，默认取 `path/his`。观衡不填此项，避免拼成 `his/his`。历史存原价，复权由 WT 结合本地因子计算。

## 在线取线

1. 策略调用 `stra_get_bars`，WtDtMgr 对可复用的序列使用内存缓存。需要回源时由 Reader 查历史和当天的实时映射。
2. 原生 `load_final_his_bars` 和 `load_raw_his_bars` 保留。WtRtRunner 仍可作为原生 Loader 出现。观衡没有给它注册 Python 历史回调，历史从 DSB 读取。
3. 沪深股票、ETF 的分钟线只取已闭合且有效的 DMB 行，缺失的时间标签保持缺失。历史按实际行向前取到请求根数，仍不足就返回可用行。合成周期只计闭合桶。日线依赖本地归档。
4. 示例 CTA 的主周期预热另行检查根数、顺序和最新闭合标签。未就绪时收到 Tick 后每分钟最多重试一次本地读取。预热未通过时跳过决策。

例如 10:30 需要 90 根 1 分钟线，当天 DMB 只有 10:21 至 10:30 共 10 根，历史足够时取历史末尾 80 根加当天 10 根。若历史只有 30 根，实际可见 40 根。盘中断流、晚启动或单根只收到部分 Tick 都可能降低信号质量，盘后归档不会追发盘中信号。

## 收盘和次日启动

托管采集启用时，使用管理器发布的同一目录、交易日历和交易时段。上海时间 15:05 起，观衡阻止启动并请求策略排空。CLI 运行的通用宿主自行停机，受管宿主在 Web 不可用时最迟从 15:30 起请求自行停机。每个 Reader 用独立编号和进程创建时间登记，进程仍存在、状态不明或登记损坏时不得授权清理。

Writer 默认 16:00 处理收盘。观衡在确认相关进程退出后发布当天的 `strategy-drained-YYYYMMDD`。Writer 的 `clearafter` 在转存和清理前检查这个文件，防止进程仍持有映射时改写数据。未配置该项的原生 Writer 不等待观衡。默认 `disablehis: true`，开启 Tick 归档时使用独立的 `tickstaging`，两种方式都不让 Writer 写正式 K 线。

22:00 采集服务独立全量查询当天的日线、1 分钟和 5 分钟线。K 线归档不需要等待策略退出，Tick 归档仍依赖 Writer。启动与换日先检查遗留 DMB，发现旧文件或损坏文件必须先等原有进程退出再隔离。采集器核验完成才发布当日就绪标记。可自动恢复的组合在下一交易日启动新进程，由 WT 重读已归档数据。范围和故障处理见[采集与归档](../qmt-market-collection.md#收盘归档)。

## 原生接口边界

以 `08b230dd` 为对照，恢复原生 IDataReader、IHisDataLoader、WtPorter 注册入口和 CTA/HFT 原生时钟路径。保留本地数据校验、复权、切片寿命、已闭合分钟边界及线程退出修复。移除当天补线接口、宽限期、跨日时钟、进程内换日与因子热重载。复权因子更新随新进程加载。

正式回测沿用 [HisDataReplayer](../../src/WtBtCore/HisDataReplayer.cpp) 读取历史，不读取盘中 DMB。原生 CSV、历史 Loader 和 `bAutoTrans` 继续有效。独立研究脚本可选择固定区间的 [QmtHistoryLoader](../../src/QmtAdapters/history/wtpy_loader.py)，须明确传入包含预热数据的起止时刻及截止时刻。

## 本地验证（ABI 11）

在 Linux x86-64 容器内重建 WT 和工程版 wtpy，通过 21 项 ABI 检查，核对 248 个导出符号。

- [在线引擎](../../tests/integration/qmt_cpp_adapters/wtpy_live_sessions.py)覆盖集合竞价、首笔 Tick、同分钟与跨分钟的 HFT 回调时间、复权订阅、收盘及退出。模拟删除 09:32 分钟线后，CTA 和 HFT 只收到已有闭合线，未为 09:32 生成回调。
- [本地取线](../../tests/integration/qmt_cpp_adapters/wtpy_local_history.py)验证本地历史和复权。另用[回测用例](../../tests/integration/qmt_cpp_adapters/wtpy_bt_range_history.py)验证 42 个场景，包括原生 Loader 与自动转存。
- [观衡 Web 回测入口](../../tests/integration/guanheng/test_wt_run_control.py)离线提交 CTA 和 HFT 任务，分别核对 CSV、逐笔 DSB 两类示例的引擎、报告日期及来源。
- [Writer](../../src/TestUnits/integration/writer_close.cpp)验证排空标记、DMB 清理与可选 Tick 暂存。模拟 QMT 返回的两只 ETF、三个周期共六组数据经原生 WtDtHelper 写入 DSB 后逐组回读。采集器使用模拟时间验证 22:00 正式归档，包括 Writer 等待策略退出的情形。

验证命令见[原生构建](../wt-native-build.md)。在线测试使用本地模拟 Tick 和真实 WT 引擎，归档测试使用模拟 QMT 与真实 DSB 编解码，不连接柜台。
