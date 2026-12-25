# 观衡与 WonderTrader 文档

本分支使用原生 WT `08b230dd` 和工程版 wtpy（ABI 12）。WT 侧 QMT 插件与构建入口位于 [src/QmtAdapters](../src/QmtAdapters/)。在线 CTA、HFT 和正式回测共用 `<storage_root>/history`。盘中分钟线由 QuoteFactory 写入，正式 K 线由观衡从 QMT 查询后发布。

## 当前设计与操作

| 想确认的内容 | 阅读入口 |
| --- | --- |
| 每个接口读哪份行情、哪些文件能清理 | [行情来源与文件布局](specs/qmt-raw-bars-loader.md) |
| Writer 的配置、Tick 和 K 线的存储关系 | [采集与 Writer 配置](qmt-market-collection.md#行情根目录与-writer-配置) |
| 收盘、补数和次日恢复 | [日内调度](qmt-market-collection.md#收盘归档) |
| 从编写 ETF 策略到观衡回测、仿真和实盘 | [ETF CTA 策略开发与观衡接入](etf-cta-strategy-guide.md) |
| Python 与 Go 同源 `TA-Lib 0.8.4` 流式指标库 | [CTA 有状态指标链指南（Python & Go）](cta-indicator-guide.md) |
| Go CTA / HFT / SEL 策略编写、FIFO 语义、`wtgo` 构建及观衡回测/在线接入 | [Go 策略开发与观衡接入](go-strategy-guide.md) |
| Python 与 Go 统一 `ctx` 选股器（策略内与盘后 `WtDtServo` 共用） | [选股器指南（Python & Go）](screener-guide.md) |
| 盘口策略登记、HFT 回报与 Tick DSB 回测 | [HFT 策略配置与观衡接入](hft-strategy-guide.md) |
| 单策略自动建组、统一参数入口和 CTA 联合回测 | [观衡策略工作区设计](guanheng-web-design.md#策略管理在线运行与回测) |
| 开发、发布顺序与代码评审 10 项必查原则 | [开发、发布与代码评审规范](development-and-review.md) |
| CTA 和 HFT 的启动入口、分账与回测 | [通用策略宿主](specs/strategy-standalone-launch-v2.md) |

## 专题索引

- [开发、发布与代码评审规范](development-and-review.md) · 开发验证、停机与发布流程、10 项评审必查清单及多轮共识机制

- [全局概览](overview.md) · WonderTrader 原生内核机制与全栈系统五大核心模块总览
- [系统设计](system-design.md) · 策略、QMT、历史查询和观衡之间的数据流
- [策略资金与持仓分账设计](strategy-allocation-design.md) · 初始资金、策略组合单、成交分配与重启对账（本地仿真和 QMT 柜台）
- [观衡启动器与 Guanheng Server](guanheng-manager-design.md) · 启动器守护、Web 服务管理、单文件配置与进程接管（附[合并评审记录](guanheng-manager-review.md)）
- [观衡 Web 客户端与服务端设计](guanheng-web-design.md) · 业务工作区、系统管理、策略预检与活动核对（附[前后端评审记录](guanheng-web-review.md)）
- [观衡电脑端与移动端设计方案（评审稿）](guanheng-mobile-design.md) · 统一登录、全权限、监听配置、手机交互与共用 API
- [观衡移动端开发与验收](guanheng-mobile-delivery.md) · 功能交付顺序、验收边界和实现进度
- [观衡原生 Android 与 Web 功能对齐](specs/guanheng-android-web-parity.md) · 功能缺口、开发顺序和跨端验收
- [观衡操作手册](../apps/guanheng_manager/README.md) · 启动、单项与批量启停、配置及排查
- [观衡公网 HTTPS 接入](guanheng-remote-access.md) · A 的 Nginx 与证书、B 的 SSH 反向隧道、登录验收及排查
- [联合交付记录](guanheng-joint-delivery.md) · 本地与无影验证范围
- [版本演进与修改历史](changelog.md) · 记录各阶段架构重构、模块变更与兼容性说明
- [系统模块与源码索引](extension-modules.md) · 工程目录结构、核心功能源码入口与验证指引
- [WT 原生构建与升级](wt-native-build.md) · 全量与核心构建、Python 封装、运行包校验及迁移
- [部署与验证](qmt-setup.md) · 构建插件、安装 Agent、配置观衡和运行回归
- [全推采集与盘后归档](qmt-market-collection.md) · 配置独立采集通道、QuoteFactory 和 DSB 发布
- [QMT 历史查询与全推性能](specs/qmt-performance-optimization.md) · Proxy 并发准入、Agent 单次回调处理多请求、K 线二进制直传与区间补数验收
- [策略示例](../strategies/wtpy_demos/README.md) · CTA 和 HFT 的在线、回测入口

`WonderTrader`的官方文档地址：<https://wondertrader.github.io/#/>

## 回测手续费模板

回测手续费模板的每个品种可以增加可选的 `minfee` 字段，表示每次实际成交（fill）的最低手续费金额。缺省或设置为 `0` 时保持原有按费率计算的行为；只有正费率且成交数量大于零时才应用最低值。示例：`"minfee": 5.0`。
