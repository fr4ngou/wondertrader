# 观衡启动器、Server 与 Web 联合交付记录

[启动器与 Server 设计](guanheng-manager-design.md)和 [Web 设计](guanheng-web-design.md)定义目标行为。下表按依赖关系说明本次实现和验证边界。新机器的安装方法见[部署说明](qmt-setup.md)，各项配置见[观衡操作手册](../apps/guanheng_manager/README.md)。

## 2026-12-14 · 启动器与 Server 分离

本次版本 `5147c45c` 在无影的 `D:\wondertrader` 快进更新，使用 `scripts\build.cmd guanheng` 和 `scripts\start-guanheng.cmd` 完成部署。沿用已有连接和配对，确认生成了 `build/guanheng-manager/guanheng.json`。下方完整安装和离线回放步骤供另行验收。

| 验证环境 | 结果 |
| --- | --- |
| 本机 | 回归 84 项通过，2 项依赖 wtpy 的离线回放跳过。前端构建通过。Chrome 使用隔离服务验证进入系统管理和保存观察参数 |
| 本机 mock | 主动重启和异常退出后，Server 重新接管三个服务，原 PID 不变 |
| 无影 Windows | 批量停服后 Web 仍可用。单独重启 Server 后，WtMonSvr、市场观察和采集调度的 PID 不变。再单停、启动市场观察，只有该进程的 PID 变化 |
| 无影上游 | 业务只读和全推只读均就绪，业务路由为本地仿真，策略交易未接入。测试时处于休市时段，只确认采集调度就绪，未验证盘中 Tick 和收盘归档 |

## 模块与验收边界

| 顺序 | 改动及交接点 | 本机验证 |
|---|---|---|
| 1 | 统一交易身份。Proxy 按当前客户端授权返回运行信息。账户每页都带来源，交易命令、核单和回报订阅携带预期身份 | 本机 gRPC、mTLS、账本重置、撤权与跨路由拒绝 |
| 2 | 分离业务、策略、全推凭据。QMT 管理器保留配对、模型和签发。Guanheng Server 负责配置发布和服务守护，Web 提供操作入口 | CSR 签发激活、指纹不一致、配置发布中断、本机票据、旧采集角色保护 |
| 3 | Web 复用业务连接直查账户和行情。策略、回测使用同一份受信清单 | 账户分项缓存、旧响应失效、异步任务恢复、原生输出索引与参数复用 |
| 4 | Server 在预览和确认时分别执行进程内预检，WatchDog 按运行编号启动。策略与 Trader 独立核验预期身份 | 服务端预检、活动核对接口、替身 WatchDog、启动结果不明与重复提交、暂停与恢复准入 |
| 5 | 观衡接管 QuoteFactory。全推目录分页、交易日日历、归档回执均带版本 | 模拟 7,003 个证券的分页、增删和客户端隔离，历史补核、重试与跨年日历 |
| 6 | 原生 DLL、Windows Job、真实 QMT 数据和跨机连接 | 单独验收。受控 mock 可验证协议，不能证明券商终端板块、实机进程生命周期或真实成交 |

## 涉及交易插件的升级

在线策略依赖自编译的 `TraderQmtProxy` 导出 `qmtChannelState` 和 `qmtStopTrader`。按[部署说明](qmt-setup.md)重新编译适配器，并核对各策略的 `trader_library` 指向新产物。原版 wtpy 两个 Porter 可继续使用。本次观衡入口调整没有改动适配器，无需为此重编 DLL。

## 操作边界

- 首次部署启动器只启动 Server。可在 Web「系统管理」中配置 WT 监控、观察任务与采集。已有 WatchDog 调度要单独核对。首次运行请先确认查看账户和执行账户的关系，柜台环境标签来自配对设置。
- 当 Proxy 进程代变化，账户缓存立即失效。已向 WT 发布过基线的 Trader 须重新启动并核对。账本重置后不能用新身份去核对或撤销旧命令。实际下单和撤单不在部署验收范围内。
- 全推凭据只供采集和补数。正常交易日从 08:00 起准备并按日冻结证券目录、同步复权因子，09:00 起启动 Writer。历史重跑核对该日清单版本。跨机先在旧机停止采集、关闭自启并核实 Writer 已退出，再迁移本地数据。禁止并行写同一目录。
- 账户页只显示有委托关联证据的运行归属，未能证明的成交留空。全局归档缺口只说明采集覆盖情况，不能据此认定某个策略缺数据。跨机时钟异常时先同步时间。

## Windows 首次部署的完整验收次序

在 Git 克隆的工程根目录逐条运行。打包会用 `git ls-files` 核对发行源码，单独解压的源码缺少索引。任何一步失败都应停止后续部署并保留输出。只更新观衡时按[操作手册](../apps/guanheng_manager/README.md)执行。

```powershell
.\scripts\setup.cmd
.\scripts\build.cmd
.\scripts\build.cmd check
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\wtpy_local_history.py
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\wtpy_bt_range_history.py --native
.\scripts\check-guanheng-web.cmd
```

前两步准备依赖、编译和生成程序。后续检查使用离线数据与本机回环服务，分别核对受管配置、通用宿主、本地行情和原生回测。最后一步将 pytest 安装在 build/web-test-tools，启动独立的 Web 测试进程检查暂停和恢复任务准入，再通过 Web 接口发起 CTA 和 HFT 离线回放并核对归档日期。执行前检查现有服务占用和磁盘空间，不删除配对、旧归档或运行记录。只在具备实际终端条件时追加只读验证。若旧 Agent 只识别静态代码清单或旧日历，需要安排一次模型升级。旧模型不会因拉取代码自动替换。

如需覆盖组合登记、启停、调度、监控、回放和归档，在工程根目录运行 `.\scripts\check-guanheng-web.cmd --full`。脚本会为当前进程补齐共享内存模块的导入路径。在线策略用替身验证，CTA 和 HFT 回测用随包样本跑 Windows 原生引擎。Windows 会跳过只适用于 POSIX 进程组的用例。

## 无影单机验收补充

- 在工程的 `build` 下使用独立的 Git 克隆，给测试 Web 分配空闲端口，例如 `scripts\start-guanheng.cmd --port 18130`。在启动器点击「打开观衡 Web」。未配置上游时，账户应显示未接入。不要为离线回测启用策略交易。
- 从回测页选择 ETF Dual Thrust，保留 2019-01-02 至 2019-01-08 的样本范围和默认参数。报告应有 5 天资金记录、80 笔回测成交，能看到策略版本、示例行情来源和本次参数。该样本没有提供初始本金，不能用账户余额代填。HFT 随包样本使用逐笔 DSB。旧报告只展示归档中能核实的内容。
- 在「系统管理 → 运行总览」点击「停止基础服务」，核对活动后确认。等三项服务均已停止，再从托盘退出启动器。核对 Server 和启动器均已退出。Windows 控制台信号工具的返回值不能单独判定服务是否已退出，超时后可重新核对。回测运行编号按北京时间生成。
