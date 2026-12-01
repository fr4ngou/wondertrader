# WonderTrader 原生能力地图

汇总 WonderTrader 原生框架已经提供的核心能力及项目接入原则，避免重复造轮子；详细条款按 [开发能力目录](../development/wondertrader-capabilities.md) 执行。

| 能力领域 | 原生模块 | 项目采用边界 |
|---|---|---|
| 行情采集与存储 | `WtDtCore`、`WtDataStorage`、`WtDtHelper` | 原生 DMB/DSB 存储与跨平台 ZSTD 压缩直读；仅自有解析器/传输通过独立插件扩展 |
| 策略调度与回测 | `WtCore`（`WtCtaEngine`）、`WtBtCore` | 复用原生调度、理论头寸与历史回放引擎；业务仅通过策略插件或受管上下文接入 |
| 订单与通道管理 | `TraderAdapter`、`WtExeFact`、`ExecuteUnit` | 复用原生订单表、拆单与通道状态机；标准 QMT 通过 `TraderQMTStandard` 插件与宿主接入 |
| 并发与框架边界 | `WtRunner`、工作线程池、事件循环 | 见 [WonderTrader 原生框架与并发模型](../architecture/wondertrader-framework.md) |
