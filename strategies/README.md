# wtpy 策略与回测

在各策略目录启动 wtpy。历史输入、运行输出和供观衡读取的归档分别指定；观衡进程只读取完成的报告。

| 目录或文件 | 职责 | 入口 |
|---|---|---|
| `strategy_v1_wtpy/` | 八 ETF 共振。标准 CTA 回调驱动原有信号、退出及分阶段份额计算。 | [Windows 历史回测](strategy_v1_wtpy/README.md)、[Mac 本地历史回测](strategy_v1_wtpy/macos-local-history.md) |
| `strategy_original/` | 固定上游原版的参考信号和组合模型，经 wtpy 回放并记录 WT 实际模拟成交。 | [原版策略与回测](strategy_original/README.md) |
| `strategy_native/` | 共用份额规划器和 wtpy 上下文适配。由策略提供信号，规划器把目标权重和可用资金转为目标份额。 | [数量阶段](strategy_native/README.md) |
| `strategy_core/` | 时间、行情、权重及数值模型等共用业务契约。 | [策略纯核](strategy_core/README.md) |
| `wtpy_backtest_archive.py` | 独立发布函数。接受任意策略身份；校验原生文件并以完整目录发布一份 v2 回执。 | [发布函数](wtpy_backtest_archive.py) |

### 给自己的策略接入观衡

1. 在独立运行目录用 `WtBtEngine` 完成回放并释放引擎。记录实际使用的初始本金、配置和行情来源。
2. 将本目录加入 Python 模块路径，调用 `wtpy_backtest_archive.publish_result`。传入原生策略目录（即含 `funds.csv`、`trades.csv` 的目录）、策略 ID、版本、显示名、运行区间及来源元数据。完整调用见[普通单 ETF 与八 ETF 的共用入口](strategy_v1_wtpy/run_backtest.py)。
3. 行情接口与真实来源分别记录。终端历史用 `qmt_terminal`，本地冻结历史用 `local_archive`，本地 CSV 用 `local_csv`，未经确认的来源用 `unspecified`。输入摘要、费用及配置应取自实际运行材料。只传可以展示的策略参数与决策，不包含账户、连接配置或密钥。
4. 资金和成交是必需表；运行产出的持仓、目标信号及平仓表自动归档。可选的逐日策略决策通过 `decisions` 传入，每项包含整数交易日 `trading_date`。页面区分「没有提供这类数据」和「已提供、记录为零」。将发布目录配置为观衡的 `backtest_archive_root`，在「回测」按策略和运行查看。

历史报告继续由原对应版本的只读解析器打开。八 ETF 的纯模型保留既有 Python 导入名 `guanheng_strategy_v1`，源码已迁入 `strategy_v1_wtpy/`，这也供旧报告解释器和现有研究工具使用。

通用归档沿用 WT 的时间口径。`trades.csv` 保存成交的自然日和分钟，`funds.csv` 保存资金结算交易日。夜盘成交保留原时间，资金曲线按结算交易日排列。
