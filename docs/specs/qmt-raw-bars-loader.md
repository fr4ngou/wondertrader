# 原生 WT 与 QMT Proxy 行情边界

WT 内核以 `08b230dd` 为基线。`src/` 内的工程适配集中在 [QmtAdapters](../../src/QmtAdapters/)，包括[独立构建入口](../../src/QmtAdapters/native/CMakeLists.txt)。可用 `git diff --exit-code 08b230dd -- src ':!src/QmtAdapters'` 检查原生目录。

## 一次行情查询经过哪些模块

| 调用方 | 数据路径 | 缺数据时 |
| --- | --- | --- |
| 在线 CTA / HFT 的 `on_tick` | 业务 QMT Proxy → `ParserQmtProxy` → 原生引擎 → 策略 | 检查业务订阅和通道。关闭 Tick 落盘不影响实时推送 |
| 在线 `stra_get_bars` | `WtDtMgr` → 缓存或 `WtDataReader` → 历史 DSB、盘中分钟 DMB | 只取本地可用记录，托管 CTA 主周期未就绪时跳过计算 |
| 正式 CTA / HFT 回测 | `WtBtEngine` → `HisDataReplayer` → K 线或 Tick DSB | 先校验本地文件。K 线可在观衡补数，逐笔数据需独立准备 |
| 观衡行情页 | 业务 Proxy → `QueryBars` → QMT Agent | Agent 按权限下载、读取 QMT 缓存。页面查询不发布 WT 历史 |
| 正式归档与区间补数 | 采集服务 → 全推 Proxy → `QueryBarsBatch` → QMT Agent | 按证券和周期记录结果，失败项可重试。有效记录经核验后发布到本地 DSB |

原生 WT 支持自定义历史加载器。工程的 [prepare_live_history](../../src/QmtAdapters/history/wtpy_loader.py) 校验时区、沪深日历、Reader 和运行包，配置休市表及 `WtDataStorage`。调用该函数不会注册 `QmtHistoryLoader`。研究脚本可按下文显式接入。

## 实盘和回测共用的历史规则

观衡配置的 `storage_root` 指向外层目录，例如 `D:/market-data`。以下路径均相对于它。[采集服务](../../apps/guanheng_manager/guanheng_manager/collection.py)设置 `writer.path`，[策略宿主](../../strategies/market_data.py)设置在线 `data.store.path` 和正式回测 `replayer.store.path`，三个值均为 `D:/market-data/history`。在线启动时移除模板里的旧 `his_path`，由 WT 自动拼接子目录。

| 路径 | 谁写入、谁读取 |
| --- | --- |
| `history/rt/{min1,min5}/SSE/510300.dmb` | QuoteFactory 按实时 Tick 合成。在线 Reader 读取，正常收盘清理 |
| `history/cache.dmb` | 原生 Writer 维护各证券的最新快照，不能用于逐笔回放 |
| `history/marker.ini`、`history/his/snapshot/YYYYMMDD.csv` | Writer 记录收盘进度和当日快照，采集服务检查收盘是否完成 |
| `history/his/{day,min1,min5}/SSE/510300.dsb` | 采集服务从 QMT 核验并发布的原价 K 线，供在线 Reader 和正式回测读取 |
| `history/his/ticks/SSE/YYYYMMDD/510300.dsb` | 外部准备或既有的 Tick 归档，供正式 HFT 回测读取 |
| `history/qmt-archive-YYYYMMDD.json`、`history/.coverage/` | 每日归档回执、按证券与周期记录的历史核验信息 |
| `calendar/`、`factors/` | 观衡发布的交易日历和采集服务同步的复权因子 |
| `work/` | 清单、采集状态、读者进程登记、排空标记和任务进度。旧缓存隔离在这里 |

## 在线取线

CTA 和 HFT 共用目录和原生 [WtDataReader](../../src/WtDataStorage/WtDataReader.cpp)，分别由 [CTA 时钟](../../src/WtCore/WtCtaTicker.cpp) 和 [HFT 时钟](../../src/WtCore/WtHftTicker.cpp) 驱动。两种引擎的触发时机和订阅语义仍各自遵循原生实现。盘中实时 Tick 到达和分钟文件更新由两条独立通道完成，同一时刻看到的最新记录可能不同。

- [MainBars 与 online_bars](../../strategies/market_data.py) 检查托管 CTA 主周期的样本数、时间顺序和末根闭合时间，不要求中间每个时间标签都存在。预热不足时，后续 Tick 每分钟最多触发一次本地重读。HFT 自行检查策略需要的样本。
- 托管 `wt_local` 使用 `adjustment: none`。采集器另行发布因子文件。自行使用原生复权功能时需配置因子来源并按复权代码取线。在线进程没有工程扩展的盘中因子刷新接口。
- 工程版 wtpy 在同步回调中复制在线查询结果。直接使用 C++ API 的策略须自行管理原生切片的有效期及并发访问，跨回调留存时先复制。

## 收盘和次日启动

上海时间 15:05 起观衡请求排空，核实进程退出后写 `work/strategy-drained-YYYYMMDD`。原生 Writer 到时自动收盘，不读取观衡标记。采集服务在原生收盘前 5 分钟（默认 15:55）关闭新 Reader 入口并独立核实进程登记。确认无占用时允许 Writer 正常收盘，仍有占用或无法确认时提前停 Writer，记录缺口并保留缓存。该检查依赖采集进程正常调度。遗留旧日或损坏的映射须在确认读者退出后隔离。

默认 16:00 原生 Writer 开始收盘，22:00 采集器独立从全推 QMT Proxy 发布正式日线、1 分钟和 5 分钟线。缺少收盘标记时仍可发布 K 线。次日通过新进程读取本地行情。详见[采集与归档](../qmt-market-collection.md#收盘归档)。

## 回测与验证

[HisDataReplayer](../../src/WtBtCore/HisDataReplayer.cpp) 使用原生历史接口。正式 CTA 回测对明确声明的周期预查 DSB，拒绝空文件、重复或倒序标签以及回测交易日内没有记录的文件。首尾交易日无记录时给出提示。中间允许停牌等正常缺口。仅当与当前 DSB 摘要匹配的 `.coverage` 明确记载有数据而文件缺失该日时才按归档矛盾拒绝。纯本地回测无需归档回执或覆盖文件。策略动态选择的其他周期仍由策略校验。HFT 正式回测要求在回测行情配置中声明 `archive_tick: true`，按标的和交易日核验文件非空、Tick 的交易日与目标日期一致。该字段声明数据已准备好，采集服务仍固定关闭 Tick 转存。示例 `hft_if` 使用随包 IF 逐笔 DSB。独立研究可显式注册固定区间的 [QmtHistoryLoader](../../src/QmtAdapters/history/wtpy_loader.py)。回测复权因子使用本地文件，原生 Porter 未导出 `feed_adj_factors` 和 `get_backtest_history_error`。

[构建与验证](../wt-native-build.md)使用 ABI 12。[本地取线](../../tests/integration/qmt_cpp_adapters/wtpy_local_history.py)覆盖 CTA、HFT 从共享目录取线、忽略旧临时归档和复权。[回测探针](../../tests/integration/qmt_cpp_adapters/wtpy_bt_range_history.py)的 `--native` 覆盖 CSV、DSB、QMT 原价 Loader 和 5 分钟线。用[采集服务测试](../../tests/integration/qmt_cpp_adapters/mock_qmt/test_collection.py)核对目录、排空与归档，用[启动测试](../../tests/integration/guanheng/test_qmt_history_loader.py)核对旧模板不会覆盖共享目录。
