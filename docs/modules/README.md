# 模块目录与代码归属

模块说明按实际代码目录划分，维护每个模块的职责边界、核心入口、事实所有者与允许的依赖方向。

| 模块文档 | 对应代码目录 | 核心职责 |
|---|---|---|
| [独立运行体宿主](wt-runtime-owner.md) | `apps/wt_runtime`、`apps/analysis_window_producer` | 受管运行时控制代、多策略分账、恢复接管与分析窗口发布；`source_closures/` 最多保留 5 个历史正式版 |
| [交易与执行接入](execution.md) | `src/TraderQMT`、`src/GuanhengExecution`、`integrations/wondertrader_execution` | QMT 标准交易插件、共享内存通信宿主、订单/成交查询与故障隔离 |
| [行情与日线数据](market-data.md) | `packages/unified-daily-data`、`packages/native-analysis-core`、`connectors/qmt_shm`、`config/native-data-variants` | 全市场日线维护、分钟历史补齐与发布、共享内存行情连接、原生行情解析 |
| [策略与数量执行](strategy-runtime.md) | `apps/guanheng/strategy_core`、`strategy_v1`、`strategy_native`、`strategy_original` | 策略契约、信号与止损状态、资金约束下的整数份额规划及回测入口 |
| [观衡工作台与读侧](observer-platform.md) | `apps/guanheng/guanheng_app`、`apps/guanheng/console`、`packages/observer-read-side` | FastAPI 只读后端、前端工作台、市场观察统计与个人自选管理 |
| [WonderTrader 原生能力地图](wondertrader-capabilities.md) | `src/WtCore`、`src/WtDataStorage`、`src/WtBtCore` | 上游框架原生引擎、存储与插件接口的能力和扩展边界 |
| [模块说明模板](TEMPLATE.md) | — | 新增模块文档的精简模板 |
