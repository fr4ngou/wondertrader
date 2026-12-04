# 策略与数量执行

研究策略集中在仓库根目录的 [strategies](../../strategies/README.md)。八 ETF 共振和原版共振通过标准 wtpy CTA 回调运行，WT 引擎拥有模拟持仓、成交与资金。八 ETF 使用的规则包保留既有 Python 导入名，以便历史报告和归档诊断继续解析。

- [八 ETF 共振](../../strategies/strategy_v1_wtpy/README.md) 使用冻结行情和分析输入计算目标权重、退出路径，再通过模拟账户的可卖份额和费用约束调整头寸。
- [原版共振](../../strategies/strategy_original/README.md) 消费固定版本原算法的参考信号，保留不同版本的执行规则。
- [数量规划器](../../strategies/strategy_native/README.md) 在给定经济目标、实际头寸和可用资金后计算整数份额；共享 wtpy 适配器读取 CTA 上下文。
- [策略纯核](../../strategies/strategy_core/README.md) 提供值类型、规范编码及可见时点核验。

## 策略编写入口

在根目录 `strategies/` 下为新策略创建子目录。回测入口和观衡发布方法见[策略目录](../../strategies/README.md)。归档由运行方发布，Web 与回测引擎分别运行。
