# wtpy 策略示例

每个目录里，`run.py` 用工程版 `WtEngine` 启动在线引擎，`runBT.py` 用工程版 `WtBtEngine` 回放历史。两个入口调用同一个 `strategy.py:create_strategy()`，HFT 的在线标的和离线回放标的分别在清单中指定。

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

使用正式行情的 CTA 回测由 WT 先读本地 DSB，并按策略请求根数确定预热范围。已有 QMT 行情连接配置时，遇到缺口才连接 Proxy。补齐数据只在当次回测使用。本地归档完整时可离线执行。HFT 的正式逐笔回放直接读取本地 Tick DSB。[正式 CTA 回测补数](../../docs/qmt-setup.md#正式-cta-回测补数)

每次回测写入工程根目录的 `build/backtests/<策略名>/<运行编号>/`。两个示例分别使用 `dual_thrust_etf` 和 `hft_if`。运行成功后观衡会读取 `funds.csv`、`trades.csv` 等原件。普通策略没有记录初始本金时展示累计净盈亏。同一策略重复运行会保留多份结果。样本价格、合约乘数及费率沿用上游演示口径，适合验证接口和回放流程。

## 在线

复制[部署模板](../strategy_v1_wtpy/online.example.json)到 `cta/online.local.json` 或 `hft/online.local.json`。填写本机客户端配置、交易绑定和三个原生插件库路径。在线运行使用 Python 协议目录 `stubs` 核验账户与连接。Dual Thrust、ETF 信号示例和 HFT 默认共用观衡发布的行情根目录、交易时段和日历。在线 `stra_get_bars` 通过同一个[工程 Reader 与 QMT 区间 Loader](../../docs/qmt-setup.md#注册-cta-历史加载器)取原价 K 线，优先使用 QMT 返回的有效数据，缺口从 `work/market/rt` 和 `history/his` 补齐。也可在命令行用 `--deployment` 指定文件。相对路径以部署文件所在目录为准。观衡使用策略目录内的文件。

在线入口统一由 `strategies.host` 通用宿主承载（各目录 `run.py` 为薄转发器；仅含 `strategy.json + strategy.py` 的两文件 V2 策略同样可直接运行），不再依赖旧版远端预检与 `expected.json`。命令行直接运行与观衡页面启动共用同一套部署校验、用户级账户排他锁、`last-writer.json` 交接核销、`runs/<run_id>/run.json` 记录及两阶段 `stop-request.json -> stop_ready` 停机协议，默认只读。部署配置须显式声明 `trade_route`（`"local_paper"` 或 `"qmt_counter"`），并与业务 Proxy 当前生效路由核对一致。执行委托需要部署文件中明确设置 `enable_execution: true` 并使用已授予 `writes_enabled` 写权限的策略客户端证书。在本地仿真路由下，DualThrust 支持在策略页或 `--params` 为单成员或同标的、同周期的多实例组合填写 `initial_cash` 启用分账执行（此时不加载原生 Trader/Executer，改由 Python `PaperChannel` 合单并按成员分账，详见[策略资金与持仓分账设计](../../docs/strategy-allocation-design.md)）。受管运行的 `commands.sqlite` 与 `generated/` 按交易身份隔离在 `strategy-runtime/` 对应恢复目录下；若示例源码目录内仍残留旧版非空的 `.online` 或 `generated` 目录，启动检查会阻止运行，请先停策略后将其归档移出。

默认在线标的是 `SSE.ETF.510300`。随包合约资料还包括 `SZSE.ETF.159915`、`SSE.STK.600000` 和 `SZSE.STK.000001`。可在观衡选择交易标的；其他股票或 ETF 请通过部署文件的 `contracts`、`commodities` 指定 UTF-8 编码的 WT 合约及品种资料，覆盖账户中需要同步的持仓。CTA 用 `stra_get_bars` 取数据。HFT 使用实时盘口，按最小交易单位买入，只卖已有可卖数量，通道恢复时保留外部挂单。HFT 的 IF 逐笔样本继续用于回测。[QMT 接入](../../docs/qmt-setup.md)

沪深白盘 CTA 和 HFT Demo 与 QuoteFactory 共用交易时段配置。启用 `env.product.rollover` 后，两种引擎使用同一个白盘时钟，推进 K 线闭合，收盘后释放 `.dmb` 映射，次日按需打开新文件并刷新历史缓存。真实柜台跨日的交易会话仍按各自的账户保护流程处理。详见[在线行情跨日](../../docs/system-design.md#通用-cta-跨交易日运行)。

## 示例来源与参数调整

策略、基础配置和历史样本取自 wondertrader/wtpy 的 `9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78`，许可证随本目录分发。[上游 demos](https://github.com/wondertrader/wtpy/tree/9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78/demos) · [MIT 许可证](LICENSE)

- CTA 取自 `Strategies/DualThrust.py`、`cta_stk` 和 `cta_stk_bt`。统一为 510300、五分钟、不复权、只做多和每次 100 份，历史不足计算窗口时等下一根。ETF 费用使用上游股票示例费率。
- HFT 取自 `Strategies/HftStraDemo.py`、`hft_fut` 和 `hft_fut_bt`。保留盘口信号、委托回报、超时撤单和通道回调，频率检查使用构造参数，盘口两侧数量合计为零时跳过本笔。
- 启动文件保留原生引擎注册方式，统一使用脚本所在目录解析路径。回测同步运行并释放引擎。示例只带使用到的时间区间，没有账户、证书或券商地址。
