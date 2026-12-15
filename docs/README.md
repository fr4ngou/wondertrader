# 观衡与 WonderTrader 文档

- [全局概览](overview.md) · WonderTrader 原生框架机制与二次开发五大模块总览
- [系统设计](system-design.md) · 策略、QMT、历史查询和观衡之间的数据流
- [观衡启动器与 Guanheng Server](guanheng-manager-design.md) · 启动器守护、Web 服务管理、单文件配置与进程接管（附[合并评审记录](guanheng-manager-review.md)）
- [观衡 Web 客户端与服务端设计](guanheng-web-design.md) · 业务工作区、系统管理、策略预检与活动核对（附[前后端评审记录](guanheng-web-review.md)）
- [观衡操作手册](../apps/guanheng_manager/README.md) · 启动、单项与批量启停、配置及排查
- [联合交付记录](guanheng-joint-delivery.md) · 本地与无影验证范围
- [版本演进与修改历史](changelog.md) · 记录各阶段架构重构、模块变更与兼容性说明
- [二次开发模块与文件](extension-modules.md) · 相对 WonderTrader 基线新增和修改了哪些文件
- [部署与验证](qmt-setup.md) · 构建插件、安装 Agent、配置观衡和运行回归
- [全推采集与盘后归档](qmt-market-collection.md) · 配置独立采集通道、QuoteFactory 和 DSB 发布
- [策略示例](../strategies/wtpy_demos/README.md) · CTA 和 HFT 的在线、回测入口
- [八 ETF 共振回测](../strategies/strategy_v1_wtpy/README.md) · 用 QMT 日线运行原生 CTA 回测

`WonderTrader`的官方文档地址：<https://wondertrader.github.io/#/>

## 回测手续费模板

回测手续费模板的每个品种可以增加可选的 `minfee` 字段，表示每次实际成交（fill）的最低手续费金额。缺省或设置为 `0` 时保持原有按费率计算的行为；只有正费率且成交数量大于零时才应用最低值。示例：`"minfee": 5.0`。
