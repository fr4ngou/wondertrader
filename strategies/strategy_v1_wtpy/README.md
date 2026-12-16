# 八 ETF 共振回测与在线 CTA

策略版本为 1.2.2。每天收盘时，用八只 ETF 的已闭合日线计算目标权重，再按回测账户的持仓、可卖份额、资金和费用换算目标份额。策略调用 wtpy 的 `stra_set_position`，成交时间、成交价和实际手续费由原版 CTA 回测引擎决定。它不依赖逐笔委托回报或盘口队列，因此使用 CTA。

## 按日期运行

使用安装了官方 `wtpy==0.9.9.3` 的 Windows 或 Linux x64 环境。使用 Python 3.12。Windows 执行 `scripts/setup.cmd` 后可直接使用 `build/wtpy/Scripts/python.exe` 和 `build/qmt-stubs`。Linux 请按[部署手册](../../docs/qmt-setup.md)安装 Proxy 的 Python 依赖并生成协议桩。客户端配置使用当前配对已签发的 SDK 配置，证书文件的相对路径按配置文件所在目录解析。需要沪深两市的交易日历和八只 ETF 的日线读取权限。

在仓库根目录运行，例如在 Windows PowerShell 中：

```powershell
python -B strategies/strategy_v1_wtpy/runBT.py --start 2024-09-09 --end 2024-09-13 --market-data-config D:/path/to/market_data.json
```

每次回测默认保存在工程根目录的 `build/backtests/resonance_v1/<运行编号>/`，观衡直接读取。如需更换公共根目录，在策略和观衡的启动环境中将 `GUANHENG_BACKTEST_ARCHIVE_ROOT` 设为同一个绝对路径。默认模拟本金为 100 万元，费用预留下限为 5 元，预算比例为 0.8，可用 `--capital`、`--fee-reserve`、`--budget-fraction` 调整。实际手续费读取 `basefiles/fees.json`。

策略通过 `stra_get_bars` 读取两个日线窗口。普通证券代码提供计算持仓市值的原价，后缀 `-` 提供等比前复权价。加载器从 WT 原生 DSB 读取本地原价日线，用本次启动固定的因子计算等比前复权。首次运行需准备 [WT 因子验收凭证](../../docs/qmt-market-collection.md#盘前复权因子)、完整的行情区间和交易日历。观衡会自动传入行情存储配置，手工回测可用上面的 `--market-data-config` 指定同一份配置。

每个窗口只使用截至当前回放日的行情，复权价按该日原价归一。加载窗口从起始日前 365 个自然日开始，至少需要 100 根共同日线才进入求值。八证券日期不一致或共同窗口内缺交易日会报错。回测全程离线读取本地 `history` 下的原价 DSB、`calendar/calendar.json` 与已同步的 `factors/`，不连接 QMT Proxy；缺数时通过盘后归档或观衡「系统管理 → 行情采集 → 区间补数」补齐。

本次运行的 WT 原始输出与 `result.json` 放在同一目录，其中 `funds.csv` 的 `dynbalance` 是累计损益，模拟权益需加初始本金。`trades.csv` 记录引擎模拟成交。`decisions.json` 保留每天的预热或执行状态、目标与诊断，成功完成后生成 `result.json`。申赎、份额等独立辅助观测沿用模型的缺失语义。

## 代码位置

| 文件或目录 | 用途 |
| --- | --- |
| `guanheng_strategy_v1/` | 八只证券的角色表、复权窗口、实际持仓周期、退出和分配规则 |
| `guanheng_strategy_core/`、`guanheng_strategy_native/` | 随策略提供的公共信号计算和数量规划源码，运行时无需安装观衡的私有策略包 |
| `strategy.py`、`market.py` | CTA 收盘调度、`stra_get_bars` 双窗口、复权归一和输入校验 |
| `cta_port.py`、`account.py`、`quantity.py` | CTA 上下文、持仓和费用采集、目标份额提交 |
| `runBT.py`、`basefiles/` | 双市场日历、Python 历史加载器、ETF 合约与费表、输出与可选归档 |

源码入口直接导入随策略目录内聚提供的 `guanheng_strategy_v1`、`guanheng_strategy_core` 与 `guanheng_strategy_native` 模块，运行时无外部私有包依赖；历史模型同时支持本地 WT 回放生成的等比前复权窗口。

## 可重复的回归

在工程根目录，用已初始化的 wtpy 环境运行。回测验收需要能加载官方原生 Porter 的 Windows 或 Linux 环境。

```powershell
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\eight_etf_cta.py
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\eight_etf_online.py
```

回测用例生成合成 DSB、本地日历和复权凭证，运行正式命令行入口并比对成交、逐日资金和归档。再从一只 ETF 的预热日线里删去一个交易日，核对回测拒收缺口。在线逻辑用例模拟 WT 的 DSB 读取和策略回调，验证本地原价与前复权日线、目标提交和账户状态恢复。两个用例都使用临时目录。

## 观衡与在线 CTA

观衡从本目录的 `strategy.json` 读取回测与在线入口、固定的八个角色标的、业绩基准和资金参数。回测启动前可以改日期和滑点。两种模式均可改资金上限、预留费用和配置比例，页面将本次参数保存为运行快照。

在线使用 Windows 或 Linux x64 官方 wtpy。将本目录的 `online.example.json` 复制为 `online.local.json`，填写已登记的策略客户端配置、账户绑定、来源标识、交易所假日表、协议桩和本机编译的插件路径。DLL 搜索目录指向实际依赖目录。观衡的「策略」页选择八 ETF 后先预览再确认启动，由 Guanheng Server 预检签发 `runs/<run_id>/expected.json`，再交由 WtMonSvr（WatchDog）传入 `run.py --settings` 启动受管进程（不支持无预检无参数裸跑 `run.py`）。仿真与实盘共用入口，账户路由由业务 Proxy 决定。默认只读，允许执行时须在 `online.local.json` 开启 `enable_execution` 并使用已授予 `writes_enabled` 的策略客户端证书。在 `local_paper` 本地仿真路由下，可在启动参数中勾选 `use_allocation`（本地仿真分账），以配置本金建立或恢复分账账本并可首次接管存量持仓，详见[策略资金与持仓分账设计](../../docs/strategy-allocation-design.md)。

在线由 WT 行情回调驱动，同一分钟最多求值一次，按最近已收盘交易日的日线求值。在线和回测都用 WT 的 `stra_get_bars` 从本地 DSB 读取原价、通过 `native_history.py` 扩展加载器按已验收因子提供前复权日线，按交易日历剔除未收盘数据并检查缺口。原生执行模式下，策略以 WT 持仓和配置本金加 WT 净盈亏估算可用资金，受配置资金上限约束，运行框架核验专用账户的资金、实际持仓、未结单和可卖份额后通过本地执行器调仓；本地仿真分账模式下，按分账成员实际权益计算目标权重（`14:57` 起停止新委托），先调减再买入，每轮串行提交一只证券，超过 30 秒未结自动申请撤单。受管运行状态与 WT 缓存按交易身份隔离在服务端部署根下的 `strategy-runtime/.../resonance_v1/<recovery_id>/`（含 `state.sqlite`、`commands.sqlite` 与 `generated/qmt-identity`）；若策略源码目录下仍残留旧版非空的 `.online` 或 `generated` 目录，启动检查会拒绝运行，须先停进程核对并归档清理。重启时自动核对账户身份、实际持仓、未结命令与保存的目标；证据不足或跨日未决时暂停调仓并提示人工核对。

回测使用本地交易日历，向前最多预热一年。日历的起始日期可以缩短预热窗口。实际回测起止日期须在日历覆盖范围内，预热和回测所需日线由 WT 本地 DSB 提供。
