# wtpy 策略示例

编写自己的策略可参照 [ETF CTA 策略开发与观衡接入](../../docs/etf-cta-strategy-guide.md) 或 [HFT 策略配置与观衡接入](../../docs/hft-strategy-guide.md)。

在线与回测均使用 [strategies.host](../host/runner.py)，按 `strategy.json` 中的 `entrypoint` 加载策略类。各目录的 `run.py` 和 `runBT.py` 将参数转发到宿主。在线用 `WtEngine`，回测用 `WtBtEngine`，标的与数据源可以分别声明。

从工程根目录依次执行 `scripts/setup.cmd` 和 `scripts/build.cmd native`，下表中的 `python` 使用 `build/wtpy/Scripts/python.exe`。Windows 和 Linux x64 均使用 Python 3.12，依赖见[原生构建说明](../../docs/wt-native-build.md)。以下命令从工程根目录执行，每个入口单独运行。

| 示例 | 在线引擎（通用宿主直连或经观衡 WatchDog 启动） | 离线回测 |
| --- | --- | --- |
| CTA · 510300 ETF 五分钟 DualThrust | `python -B -m strategies.host run dual_thrust_etf` 或观衡「策略」确认启动 | `python -B -m strategies.host backtest dual_thrust_etf`（或 `cta/runBT.py`） |
| HFT · 盘口策略 | `python -B -m strategies.host run hft_if` 或观衡「策略」确认启动 | `python -B -m strategies.host backtest hft_if`（或 `hft/runBT.py`） |
| CTA · ETF 均线与区间突破 | `python -B -m strategies.host run etf_signal_lab` 或观衡「策略 → 组合管理」 | 观衡「回测 → 新建回测」 |

### ETF 组合联调

选择「ETF 均线与区间突破示例」并创建一个 CTA 组合。主策略默认用 `ma`，计算收盘价是否高于前五根 K 线的均价。添加一个成员（例如 `range_etf`），将 `rule` 设为 `breakout`，计算收盘价是否突破前五根 K 线的最高价。两个成员可分别设置证券和窗口。在线部署使用 `cta_signal_lab/online.local.json`，按下文准备只读账户连接，`enable_execution` 必须为 `false`。组合运行日志会输出各成员的规则、标的和信号。回测用 WT 正式历史 DSB 中的原价日线，按每次 100 份生成模拟目标，两个规则可分别运行。

## 回测

历史样本随目录提供。CTA 从 2019-01-02 回放到 2019-01-08，CSV 还包含前几天的数据，供主周期预热。HFT 回放 2021-01-04 的上游逐笔 DSB，买卖盘口驱动信号和模拟撮合。从观衡启动时，日期由 `strategy.json` 预填，可以在页面修改。直接执行脚本且未传日期时沿用 `configbt.yaml`。扩大区间需要对应的历史样本、交易日历和合约资料。

使用正式行情的 CTA 回测由 WT 从本地 `.dsb` 按实际记录向前取预热数据。历史中间缺行不会触发远程请求，根数不足时由策略判断是否具备计算条件。正式 HFT 回测要求策略的 `market_data.backtest.archive_tick` 为 `true`，逐日读取 `history/his/ticks/<交易所>/<交易日>/<证券代码>.dsb`。观衡采集只归档 K 线，逐笔文件需另备。`--market-data-config` 优先指定本地行情与日历配置，未提供时可从 `--deployment` 解析路径。详见[正式 CTA 本地回测](../../docs/qmt-setup.md#正式-cta-本地回测)。

每次回测写入工程根目录的 `build/backtests/<策略名>/<运行编号>/`。两个示例分别使用 `dual_thrust_etf` 和 `hft_if`。运行成功后观衡会读取 `funds.csv`、`trades.csv` 等原件。普通策略没有记录初始本金时展示累计净盈亏。同一策略重复运行会保留多份结果。样本价格、合约乘数及费率沿用上游演示口径，适合验证接口和回放流程。

## 在线

复制[部署模板](common/online.example.json)到 `cta/online.local.json` 或 `hft/online.local.json`。填写本机客户端配置、交易绑定和原生插件库路径。CLI 可用 `--deployment` 指定文件。受管在线策略与 QuoteFactory 共用行情根目录、时段和日历。策略使用业务 QMT Proxy 接收 Tick，K 线只读本地 `history/his` 和 `history/rt`。盘中缺线时保留实际数据。收盘先停策略再清 DMB，次日用新进程读取归档。[安装与验证](../../docs/qmt-setup.md#在线取线与原生库升级)

在线入口统一由 `strategies.host` 通用宿主承载（各目录 `run.py` 为薄转发器；仅含 `strategy.json + strategy.py` 的两文件 V2 策略同样可直接运行），不再依赖旧版远端预检与 `expected.json`。命令行直接运行与观衡页面启动共用同一套部署校验、用户级账户排他锁、`last-writer.json` 交接核销、`runs/<run_id>/run.json` 记录及两阶段 `stop-request.json -> stop_ready` 停机协议，默认只读。部署配置须显式声明 `trade_route`（`"local_paper"` 或 `"qmt_counter"`），并与业务 Proxy 当前生效路由核对一致。执行委托需要部署文件中明确设置 `enable_execution: true` 并使用已授予 `writes_enabled` 写权限的策略客户端证书。在本地仿真和 QMT 柜台路由下，DualThrust 支持在策略页或 `--params` 为各成员填写正数 `initial_cash` 启用分账执行，按标的和周期分别合单。实盘须提供 `live_allocation_rules`，在观衡首次启动时确认实盘目标（此时不加载原生 Trader/Executer，改由 Python `PaperChannel` 合单并按成员分账，详见[策略资金与持仓分账设计](../../docs/strategy-allocation-design.md)）。受管运行的 `commands.sqlite` 与 `generated/` 按交易身份隔离在 `strategy-runtime/` 对应恢复目录下；若示例源码目录内仍残留旧版非空的 `.online` 或 `generated` 目录，启动检查会阻止运行，请先停策略后将其归档移出。

默认在线标的是 `SSE.ETF.510300`。随包合约资料还包括 `SZSE.ETF.159915`、`SSE.STK.600000` 和 `SZSE.STK.000001`。可在观衡选择交易标的；其他股票或 ETF 请通过部署文件的 `contracts`、`commodities` 指定 UTF-8 编码的 WT 合约及品种资料，覆盖账户中需要同步的持仓。CTA 用 `stra_get_bars` 取数据。HFT 使用实时盘口，按最小交易单位买入，只卖已有可卖数量，通道恢复时保留外部挂单。HFT 的 IF 逐笔样本继续用于回测。[QMT 接入](../../docs/qmt-setup.md)

沪深白盘 CTA 和 HFT Demo 收盘后退出。下一交易日启动新进程，读取本地原价归档。两个引擎分别使用原生时钟，K 线来自同一套本地目录。详见[收盘和次日启动](../../docs/specs/qmt-raw-bars-loader.md#收盘和次日启动)。

## 示例来源与参数调整

策略、基础配置和历史样本取自 wondertrader/wtpy 的 `9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78`，许可证随本目录分发。[上游 demos](https://github.com/wondertrader/wtpy/tree/9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78/demos) · [MIT 许可证](LICENSE)

- CTA 取自 `Strategies/DualThrust.py`、`cta_stk` 和 `cta_stk_bt`。统一为 510300、五分钟、不复权、只做多和每次 100 份，历史不足计算窗口时等下一根。ETF 费用使用上游股票示例费率。
- HFT 取自 `Strategies/HftStraDemo.py`、`hft_fut` 和 `hft_fut_bt`。保留盘口信号、委托回报、超时撤单和通道回调，频率检查使用构造参数，盘口两侧数量合计为零时跳过本笔。
- 启动文件保留原生引擎注册方式，统一使用脚本所在目录解析路径。回测同步运行并释放引擎。示例只带使用到的时间区间，没有账户、证书或券商地址。
