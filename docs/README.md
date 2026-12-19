# 观衡与 WonderTrader 文档

- [全局概览](overview.md) · WonderTrader 原生内核机制与全栈系统五大核心模块总览
- [系统设计](system-design.md) · 策略、QMT、历史查询和观衡之间的数据流
- [策略资金与持仓分账设计](strategy-allocation-design.md) · 初始资金、策略组合单、成交分配与重启对账（本地仿真首版）
- [观衡启动器与 Guanheng Server](guanheng-manager-design.md) · 启动器守护、Web 服务管理、单文件配置与进程接管（附[合并评审记录](guanheng-manager-review.md)）
- [观衡 Web 客户端与服务端设计](guanheng-web-design.md) · 业务工作区、系统管理、策略预检与活动核对（附[前后端评审记录](guanheng-web-review.md)）
- [观衡电脑端与移动端设计方案（评审稿）](guanheng-mobile-design.md) · 统一登录、全权限、监听配置、手机交互与共用 API
- [观衡移动端开发与验收](guanheng-mobile-delivery.md) · 功能交付顺序、验收边界和实现进度
- [观衡操作手册](../apps/guanheng_manager/README.md) · 启动、单项与批量启停、配置及排查
- [观衡公网 HTTPS 接入](guanheng-remote-access.md) · A 的 Nginx 与证书、B 的 SSH 反向隧道、登录验收及排查
- [联合交付记录](guanheng-joint-delivery.md) · 本地与无影验证范围
- [版本演进与修改历史](changelog.md) · 记录各阶段架构重构、模块变更与兼容性说明
- [系统模块与源码索引](extension-modules.md) · 工程目录结构、核心功能源码入口与验证指引
- [WT 原生构建与升级](wt-native-build.md) · 全量与核心构建、Python 封装、运行包校验及迁移
- [部署与验证](qmt-setup.md) · 构建插件、安装 Agent、配置观衡和运行回归
- [全推采集与盘后归档](qmt-market-collection.md) · 配置独立采集通道、QuoteFactory 和 DSB 发布
- [策略示例](../strategies/wtpy_demos/README.md) · CTA 和 HFT 的在线、回测入口
- [八 ETF 共振回测与在线 CTA](../strategies/strategy_v1_wtpy/README.md) · 基于本地原价 DSB 与复权因子运行原生 CTA 回测、在线调仓与仿真分账

`WonderTrader`的官方文档地址：<https://wondertrader.github.io/#/>

## 回测手续费模板

回测手续费模板的每个品种可以增加可选的 `minfee` 字段，表示每次实际成交（fill）的最低手续费金额。缺省或设置为 `0` 时保持原有按费率计算的行为；只有正费率且成交数量大于零时才应用最低值。示例：`"minfee": 5.0`。
