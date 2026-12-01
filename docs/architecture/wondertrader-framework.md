# WonderTrader 原生框架与并发模型

类型：长期架构说明。适用源码基线：`08b230dd05facf6d650d949bfe51054115a2ecb1`。详细业务分工见 [系统架构总览](overview.md)，能力边界见 [WonderTrader 原生能力地图](../modules/wondertrader-capabilities.md)。

## 运行单元与职责

| 层 | 原生模块 | 负责的事实或行为 |
|---|---|---|
| 宿主 | `WtRunner`、`WtBtRunner`、各 Porter | 装配配置、插件与引擎，管理进程生命周期 |
| 数据接入 | `IParserApi` / `IParserSpi`、`ParserAdapter` | 行情连接、订阅、合约归一与回调分发 |
| 数据落地 | `WtDtCore`、`IDataWriter`、`WtDataStorage` | 时段准入、实时 tick/分钟落盘、历史 DSB 归档与广播 |
| 数据读取 | `WtDtMgr` / `IDataReader`、`WtDtServo` | 策略历史切片、周期组合与实时读口 |
| 策略引擎 | `WtCore`（CTA/SEL/HFT） | 策略调度、上下文、理论头寸与执行路由 |
| 目标执行 | `WtExecMgr`、`ExecuteUnit`、`WtExeFact` | 目标汇聚、风控过滤、拆单与撤单超时控制 |
| 交易接入 | `ITraderApi` / `ITraderSpi`、`TraderAdapter` | 登录、查询、下单、撤单、成交推送与通道状态 |
| 回测 | `WtBtCore`、历史回放器 | 确定性回放时钟、撮合与绩效统计 |

## 并发与同步边界

- **策略回调线程池（`poolsize`）**：`poolsize=0` 时在调度主线程串行执行；`poolsize>0` 时 `on_schedule` 等待同批策略完成后再汇聚目标。
- **行情与分钟调度锁**：`WtCtaEngine` 定时器在分钟闭合处持有内部互斥锁；该锁不覆盖外部 SDK 异步回报线程。
- **实时落盘队列（`WtDataWriter`）**：`async=true` 时采用单写队列串行落盘，文件块指针与缓存各受局部锁保护；受管退出须先停准入并排空队列。
- **交易插件与共享状态**：标准交易插件（`TraderQMTStandard`）内部线程保护订单身份映射与提交队列；无状态入参校验在异常熔断块之外直接拒绝，避免单次坏输入误伤健康通道。
