# 原版共振 wtpy 策略

固定上游算法生成 BUY/SELL 信号，`run` 用 wtpy 的 `WtBtEngine` 回放这些信号。引擎负责持仓、条件委托、T+1、撮合及费用。冻结输入中的策略版本决定使用日线执行或开盘分钟执行。上游算法标识为 `resonance-original-351f9d5-stable`。[固定上游源码](https://github.com/OrangesHuang/Resonance/tree/351f9d58152e10efd2447c997b8ee4db66b5ac6a)

该包在独立子进程运行上游34份经过SHA-256核对的纯计算源码，输出原版信号、五灯、组合曲线和数据检查。用户提供的上游检出保存在本机；本包保存自有适配代码及来源清单。当前上游未声明许可证，源码复制与再发行资格另行核实。

## 用 wtpy 回测

在仓库根目录，用配置好 wtpy 和当前构建 WtBtPorter 的 Python 3.12+ 环境运行。此环境需要能导入 `guanheng_wt_runtime`、`guanheng_strategy_native` 及其依赖。输出目录每次指定新路径。下面使用仓库提供的合成日线夹具，`$python`、`$porter`、`$deps` 分别替换为解释器、与 wtpy 安装一致的 WtBtPorter.dll 和其依赖 DLL 目录。

```powershell
& $python -B src/QmtAdapters/wtpy_windows.py --porter $porter --dll-dir $deps strategies/strategy_original/run.py run `
  --input tests/integration/original_native/fixtures/cash-wt-input.json `
  --basefiles strategies/strategy_v1_wtpy/example --log dist/WtBtRunner/logcfgbt.yaml `
  --built-porter $porter --output .qmt-runtime/original-cash-001 --archive-root .qmt-runtime/archives
```

Mac 已配置引擎环境后可以直接启动。`WT_PY` 和 `PORTER` 分别指向该环境的 Python 和实际加载的动态库。

```sh
"$WT_PY" -B strategies/strategy_original/run.py run \
  --input tests/integration/original_native/fixtures/cash-wt-input.json \
  --basefiles strategies/strategy_v1_wtpy/example --log dist/WtBtRunner/logcfgbt.yaml \
  --built-porter "$PORTER" --output .qmt-runtime/original-cash-001 --archive-root .qmt-runtime/archives
```

`--input` 是冻结的 `guanheng.original-native-replay-input.v1`，包含参考信号、原始行情、执行版本和交易日历。历史由该文件中的 OHLC、成交量和成交额提供，每次回放使用新建的空存储目录。基础资料须覆盖冻结输入中的全部执行证券；例如开盘版本的参考信号 589680 映射到执行证券 588230，合约表须包含 588230。开盘版本在首个执行日上午开始调度，09:31 计算限价，09:32 交给引擎撮合，15:00 记录结果。

`outputs_bt/original_wtpy/` 保存原生资金、逐笔成交、持仓、信号和平仓 CSV。运行根目录的 `decisions.json` 保留完整逐日决策。`--archive-root` 发布可在观衡回测页查看的原生文件、公开决策与行情来源；该参数可省略。

源码入口 `run.py run` 和 `run_backtest.py` 都会自动找到同仓库的归档发布模块。安装 wheel 后使用 `resonance-original run` 时，如需 `--archive-root`，请将工程的 `strategies` 目录加入该进程的 `PYTHONPATH`。`prepare` 和 `run` 使用观衡运行时与策略依赖；`reference`、`export` 可在纯标准库环境中使用。

## 离线生成和核对参考信号

仓库根目录执行，输出父目录须已存在，每次指定新文件：

```powershell
python -B strategies/strategy_original/run.py export --database "<原版etf_monitor.db>" --output "research/resonance-20261105/original-input.json"
python -B strategies/strategy_original/run.py reference --source "research/resonance-20261105/upstream-resonance" --input "research/resonance-20261105/original-input.json" --output "research/resonance-20261105/original-report.json"
python -B strategies/strategy_original/run.py prepare --input "research/resonance-20261105/original-input.json" --reference-report "research/resonance-20261105/original-report.json" --output "research/resonance-20261105/original-wt-input.json"
```

`export` 通过只读事务读取原库已提交业务行，保存默认九证券及必要参考证券。可用 `--codes 510300,588000` 指定原监控标的。日历、成交额和融资序列保存完整预热。`export` 和 `reference` 只依赖 Python 标准库。`reference` 默认最多 120 秒，可用 `--timeout-seconds` 设定 0 至 600 秒内的正值。源码差异、错序、重复、非法数值和缺必要参考证券会导致验证失败。

上游参考检出可通过 `git clone https://github.com/OrangesHuang/Resonance.git <本地目录>` 获取，随后 `git -C <本地目录> checkout 351f9d58152e10efd2447c997b8ee4db66b5ac6a`。运行时对照随包 `source_manifest.json` 核验实际内容，分支名不能代替内容校验。

## 输入和报告

`export`生成 `guanheng.resonance-original-input.v1`；也可以提供相同格式的冻结JSON，顶层为：

| 字段 | 含义 |
|---|---|
| schema / upstream_commit | 协议及固定原版提交 |
| data_kind / source | synthetic或historical-final；来源、采集时刻、复权说明及未知可知时间 |
| units | 价格CNY/share、份额1e8-share、市场金额1e8-CNY、成交量保持原来源单位 |
| codes / daily | 交易证券与按六位代码分组的升序原etf_daily行 |
| turnover / margin | 日期及total_amount_yi / fin_balance_yi，原事实日期保持 |
| calendar / evaluation_start | 原交易日历、组合信号裁剪起点（默认2021-01-01） |

日线字段由 `reference.py::DAILY_FIELDS`固定。辅助事实缺失保留null，不能以零冒充无申赎，也不能把589000映射为589680。原库若没有复权/首次发布时间，快照仍保留未知。

报告 `guanheng.resonance-original-report.v1`包含：

- `strategy_results`：全部预热历史的原路由结果。其轮次收益可能按信号收盘计算。
- `trades_by_code`：按起点筛选的原BUY/SELL信号。
- `resonance`：五灯及历史，独立于专属交易算法。
- `portfolio`：原组合原始结构，history、trade_log、收益、回撤及未平仓结果。归一化初值1.0。
- `data_audit`：输入覆盖、缺失、日历缺口和可复算派生字段比较；不匹配保留实际计数。
- `model`：原成交时点、分配、零费用、浮点份额、历史最终行和逐时点限制。

原组合在**下一交易日收盘**成交；首个买点可用全仓，新BUY按全部权益等权分配，SELL释放现金且其余仓位保持。费用、滑点、100份整手、涨跌停、流动性和券商约束需要后续独立模型验证。当前报告用于原组合对照，`execution_qualified`和`point_in_time_qualified`始终为false。当前观衡仅公开WT原版的original-native身份与人民币模型；该非WT原组合结果只保留在Git忽略研究目录，作为内部核对。

## 内部参考与公开范围

WT回测继续通过固定原版算法冻结BUY/SELL信号和 `reference_report`，核同完整输入及报告摘要。观衡公开入口仅保留原版WT策略；非WT原组合的App导入CLI、报告API及专属页面已退出。原组合研究文件和已发行阶段原件留在Git忽略研究目录，不作为线上策略、账户或收益记录。

## 验证边界

真实引擎回归覆盖两种日线执行版本，并逐字段比对已保存的原生决策、头寸、费用和现金模型。另一个合成分钟样本验证开盘信号映射、跨日成交与资金核账。已安装本工程依赖的 wtpy 环境中，将 `WTPY_TEST_PORTER` 设为待验证的 WtBtPorter 文件，再执行 `python -B tests/integration/strategy_original/test_wtpy_execution.py -v`。Windows 的独立依赖目录可用 `WTPY_TEST_DLL_DIR` 指定。

数据检查只比较可由快照重建的字段：量比/量概率、完整60行窗口位置、无近期折算的份额概率、存量组件综合分数、recalc口径方向分数。原始seed与recalc使用不同方向口径，检查结果保持分项，回放始终使用输入已存行。真实首次发布时间、原始复权因子、缺失前部历史、折算附近处理和原作者收益复现需要相应原件。

规格和目录规则见 [策略目录规格](../../docs/specs/strategy-catalog.md) 与 [策略运行模块](../../docs/modules/strategy-runtime.md)。构建使用普通Flit包，无须修改现有发行闭包；安装和生产切换分别验收。
