# 观衡工作台与只读观察后端

源码目录：`apps/guanheng/guanheng_app/`、`apps/guanheng/console/`、`packages/observer-read-side/`。提供独立于交易运行的只读分析平台与个人自选管理服务。

## 核心职责

- **交易与展示彻底解耦**：观衡仅以只读方式消费运行时发布快照、历史归档与账户只读投影；关闭、重启或升级观衡不影响 WonderTrader 行情采集与策略交易运行。
- **后台读侧（`guanheng_app`）**：基于 FastAPI 提供总览、行情、市场观察、策略、回测、账户与交易记录接口，使用有界读池与只读缓存，部分数据缺失时降级展示其余可用字段与具体原因。
- **前端工作台（`console`）**：基于 React、Vite、Apache ECharts 与 Dockview 构建桌面/移动端自适应布局，详细视觉qa基线见 [design-qa.md](../../apps/guanheng/console/design-qa.md)。
- **只读运行体包（`packages/observer-read-side`）**：向展示后端提供独立隔离的策略状态与分账归属只读投影解析，不持有写权限或执行命令入口。
