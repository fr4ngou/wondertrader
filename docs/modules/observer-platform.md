# 观衡工作台与只读观察后端

源码目录：`apps/guanheng/guanheng_app/`、`apps/guanheng/console/`、`packages/observer-read-side/`。提供独立于交易运行的只读分析平台与个人自选管理服务。

## 核心职责

- **交易与展示彻底解耦**：观衡仅以只读方式消费运行时发布快照、历史归档与账户只读投影；关闭、重启或升级观衡不影响 WonderTrader 行情采集与策略交易运行。
- **后台读侧（`guanheng_app`）**：基于 FastAPI 提供总览、行情、市场观察、策略、回测、账户与交易记录接口，使用有界读池与只读缓存，部分数据缺失时降级展示其余可用字段与具体原因。
- **前端工作台（`console`）**：基于 React、Vite、Apache ECharts 与 Dockview 构建桌面/移动端自适应布局，详细视觉qa基线见 [design-qa.md](../../apps/guanheng/console/design-qa.md)。
- **只读运行体包（`packages/observer-read-side`）**：向展示后端提供独立隔离的策略状态与分账归属只读投影解析，不持有写权限或执行命令入口。

## WT 服务组健康状态

`GET /v1/ui/operations/status` 保留 `guanheng.operations.v2` 的主实例字段。`collection` 表示主实例发布的采集组件。跨实例值班看可选的 `service_group`。

观衡启动设置 `wt_instance_catalog`（环境变量 `GUANHENG_WT_INSTANCE_CATALOG`）接收只读实例清单的绝对路径，默认空串，省略服务组投影。沿用 `guanheng.wt-instance-catalog.v1`，七个服务可登记为一个主实例加六个清单成员，也可全部登记在清单中。每个成员用 `label` 和 `wt_current_file` 指定公开名称和 CURRENT 绝对路径，原有固定四字段身份也可使用。清单只指向 WT 公开收据，不需要服务控制配置、环境文件或凭据。

```json
{
  "schema": "guanheng.wt-instance-catalog.v1",
  "instances": [
    {"label": "行情采集", "wt_current_file": "<采集服务公开指针的绝对路径>"},
    {"label": "策略执行", "wt_current_file": "<策略服务公开指针的绝对路径>"}
  ]
}
```

每次运维读取按 CURRENT 的控制代、实例和配置摘要核对 status，再查询本机运行进程和组件 PID。组内 `services` 逐项给出公开服务名、有效状态、就绪标志、运行进程存活结果和各组件的脱敏问题。故障或未就绪的发布、进程失活、缺少必需 PID、收据无法核实均进入 `faulted_services`；业务仍就绪且仅诊断降级的服务进入 `degraded_services`。两份名单互斥。`counts` 汇总本次总数、就绪、故障和降级数。进程存活只说明这一刻该 PID 存在，行情新鲜度沿行情事实核实。

WT 控制结果中的 `runtime_pid` 来自 status 根字段 `pid`。观衡只公开 `pid_alive`，为 `false` 表示已核实退出，为 `null` 表示缺 PID 或存活未知。宿主内分析窗口沿宿主 PID 核验。组件发布的 `warning_codes` 接受 `output_truncated`、`pipe_read_degraded`、`unrecognized_structured_line`，组内 `issues` 仅返回安全的 `code` 和中文 `label`。只有旧 `error_code` 的发布继续显示原故障。清单中的未知名称显示为“WT 服务”及其序号，状态页按既有 15 秒刷新周期重读，也可手动刷新。
