# wtpy 策略示例

每个目录里，`run.py` 用原版 `WtEngine` 启动在线引擎，`runBT.py` 用原版 `WtBtEngine` 回放历史。两个入口调用同一个 `strategy.py:create_strategy()`，标的、策略类和参数一致。

在支持官方 wheel 的 Windows x64 或 Linux x64 环境安装 wtpy。新环境可使用独立的 Python 3.10 环境运行 `python -m pip install "numpy<2" wtpy==0.9.9.3`。该版本的 pandas 1.3.5 与 NumPy 1.x 的二进制接口配套。以下命令从工程根目录执行，每个入口单独运行。

| 示例 | 在线引擎（本地模拟柜台） | 离线回测 |
| --- | --- | --- |
| CTA · 510300 ETF 五分钟 DualThrust | `python strategies/wtpy_demos/cta/run.py` | `python strategies/wtpy_demos/cta/runBT.py` |
| HFT · IF 主力盘口策略 | `python strategies/wtpy_demos/hft/run.py` | `python strategies/wtpy_demos/hft/runBT.py` |

## 回测

历史样本随目录提供。CTA 从 2019-01-02 回放到 2019-01-08，CSV 还包含前几天的数据，供主周期预热。HFT 回放 2021-01-04 的上游逐笔 DSB，买卖盘口驱动信号和模拟撮合。从观衡启动时，日期由 `strategy.json` 预填，可以在页面修改。直接执行脚本且未传日期时沿用 `configbt.yaml`。扩大区间需要对应的历史样本、交易日历和合约资料。

每次回测写入工程根目录的 `build/backtests/<策略名>/<运行编号>/`。两个示例分别使用 `dual_thrust_etf` 和 `hft_if`。运行成功后观衡会读取 `funds.csv`、`trades.csv` 等原件。普通策略没有记录初始本金时展示累计净盈亏。同一策略重复运行会保留多份结果。样本价格、合约乘数及费率沿用上游演示口径，适合验证接口和回放流程。

## 在线

两个示例的 `config.yaml` 默认加载原版 `ParserUDP` 和 `TraderMocker`。启动后在控制台或 `Logs/` 查看 `[demo] Trading channel ready`。本地行情源需要另外提供 WT 格式的 UDP 数据，向 9001 端口发送行情，查询地址为 `127.0.0.1:3997`。没有行情推送时策略等待 Tick。CTA 的历史预热读取 `./realtime/` 下 WT 格式的历史和盘中数据；也可以在应用入口注册QMT 的 Python 历史加载器。Ctrl+C 结束独立的示例进程。

要使用自己的通道，复制示例到运行目录，在副本中配置有效的当期合约、交易日历、Parser 和 Trader。CTA 执行器的通道 ID 在 `executers.yaml`，HFT 在 `run.py` 的 `add_hft_strategy(..., trader=...)`。QMT 适配器的接入范围是沪深股票和 ETF；HFT 这里使用期货标的及双向交易逻辑。HFT 上游策略在通道就绪时还会对该标的未纳入管理的挂单发起撤单，应使用专用模拟环境演示。[QMT 接入和历史加载器](../../docs/qmt-setup.md)

## 示例来源与参数调整

策略、基础配置和历史样本取自 wondertrader/wtpy 的 `9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78`，许可证随本目录分发。[上游 demos](https://github.com/wondertrader/wtpy/tree/9fd4cd98feaa6fa2ea084741b3bb2adbe2b6bd78/demos) · [MIT 许可证](LICENSE)

- CTA 取自 `Strategies/DualThrust.py`、`cta_stk` 和 `cta_stk_bt`。统一为 510300、五分钟、不复权、只做多和每次 100 份，历史不足计算窗口时等下一根。ETF 费用使用上游股票示例费率。
- HFT 取自 `Strategies/HftStraDemo.py`、`hft_fut` 和 `hft_fut_bt`。保留盘口信号、委托回报、超时撤单和通道回调，频率检查使用构造参数，盘口两侧数量合计为零时跳过本笔。
- 启动文件保留原生引擎注册方式，统一使用脚本所在目录解析路径。回测同步运行并释放引擎。示例只带使用到的时间区间，没有账户、证书或券商地址。
