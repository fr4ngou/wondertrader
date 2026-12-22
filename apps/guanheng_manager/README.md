# 观衡启动器和 Guanheng Server

观衡业务和系统管理共用一套登录。首次安装或从票据版升级时，先完成工程部署并关闭 Guanheng Server，在服务器本机从 PowerShell 执行以下命令。自定义部署时，将 `--root` 后的值替换成实际部署目录。

```powershell
& .\build\guanheng\.venv\Scripts\python.exe -B .\scripts\guanheng_manager.py set-login --root .\build\guanheng-manager --username operator
& .\scripts\start-guanheng.cmd
```

将 `operator` 换成观衡用户名。命令会要求输入两次观衡密码，最少 15 个字符。密码和 WtMonSvr、QMT 各自的登录凭据独立。忘记密码时，停止 Guanheng Server 后在本机重新执行 `set-login`。

等启动器显示「运行中」，点击「打开观衡 Web」。也可以打开 `http://127.0.0.1:18120`，使用启动器显示的实际端口。登录后在左侧「系统管理」管理服务、连接和策略登记。选择「系统管理 → 登录与安全」可以修改密码、退出当前设备或退出全部设备。会话过期或 Server 重启后，在原网址重新登录。Server 的 HTTP 端口均绑定本机回环地址。

系统管理和业务页共用左侧导航、顶部栏和浏览器主题。右侧标签可切换运行总览、上游网关连接、市场观察、行情采集、WT 策略服务、日志与诊断和系统设置。修改这些页面后需重新构建观衡前端。

## 日常操作

- Windows 启动器使用原生固定小窗口，不监听端口。Server 默认使用本机 18120。双击托盘图标或重复启动会激活已有窗口。关闭窗口保留托盘。要改 Server 端口，先停止服务端，保存新端口后再启动。
- 系统管理的「运行总览」支持逐项或一键启停 QuoteFactory、市场观察和 WtMonSvr。首次部署默认只启动 Server。可在「系统设置」指定随 Server 启动的服务。已有 WT 调度按其自身设置执行。
- 只重启 Server 时，独立服务和策略继续运行，守护暂时中断。恢复后核实进程身份再接管。要完全停机，请先在 Web 停止基础服务，再从托盘退出。停止 WtMonSvr 或批量停止前会核对回测、在线策略、归档和在途操作。无法核实时保留相关进程。
- 首次迁移到工程版 wtpy 请按[原生构建与升级](../../docs/wt-native-build.md)完成安装。之后仅更新观衡时按完整停机顺序操作，再运行 `scripts\build.cmd guanheng`，无需停止 QMT 或 QMT Proxy。

### 服务端口与启动日志

日常启动不需要传端口。启动器未运行时，`scripts\start-guanheng.cmd --port 18130` 和 `scripts\start-guanheng-manager.cmd --web-port 18130` 都会将 Server 端口保存为 18130。已有启动器在运行时，重复启动只会唤醒窗口。

点击「展开启动日志」可查看 Server 的进程号和近期日志。勾选「Windows 登录时启动」后，下次登录时启动器会驻留托盘。点击「打开观衡 Web」才会调用默认浏览器。

## 只维护一份服务端配置

依次执行 `scripts\setup.cmd` 和 `scripts\build.cmd`，在 `build/guanheng-manager` 首次生成 `guanheng.json`。启动器和 Web 共用这份配置。可在 Web 修改，或先停止 Server 再手工改文件。保存后重启受影响的服务。更新业务连接、策略目录或回测根目录后还要重启 Server。

| 配置项 | 对应位置 |
| --- | --- |
| `server_port` | Guanheng Server 的 Web 端口，默认 18120，在启动器修改 |
| `public_origin` | A 提供的公网 HTTPS 地址，默认空字符串，保存后重启 Guanheng Server |
| `public_proxy_port` | B 上供 SSH 隧道连接的回环 HTTP 端口，默认 18121，保存后重启 Guanheng Server |
| `wt_monitor_port`、`allow_group_control`、`strategy_root`、`backtest_archive_root`、`strategies` | WT 策略服务 |
| `storage_root`、`collection_enabled`、`collection` | 行情采集 |
| `observation` | 市场观察 |
| `autostart_services`、`theme` | 系统设置 |

版本目录、原生组件参数和本地状态由程序生成，无需手工维护。导出设置不含客户端私钥、登录材料、运行状态和上游连接。换机后重新登记凭据和连接。

### 通过 A 的公网 HTTPS 访问 B

A 提供公网 HTTPS，B 主动建立 SSH 反向隧道。登录后，公网和本机浏览器均可操作策略与系统管理。公网会话使用 `Secure` Cookie，「退出全部会话」同时撤销两个入口的会话。部署步骤、证书续期和故障排查见[观衡公网 HTTPS 接入](../../docs/guanheng-remote-access.md)。

## 登录 WtMonSvr 和登记策略组

启动 WtMonSvr 后，打开 [WT 原生控制台](http://127.0.0.1:8080/console/index.html)（改过端口时用实际端口）。使用本机 `build/guanheng-manager/defaults/wt-login.json` 里的 `loginid` 和 `password` 原值登录，无需手动转换。请勿分享此文件。观衡 Web 日常使用无需另行登录该控制台。

升级旧版时先停止相关服务并退出启动器，再按[升级步骤](../../docs/wt-native-build.md)构建。初始化会为旧版自动创建的账号更新登录格式，保留用户名、原密码和原有启停授权。若本机密码被手工改过，初始化会提示核对，不会重置密码。外部登记的登录材料保持原样，未指定 `password_format` 时仍按原生 API 入参使用。

在「系统管理 → WT 策略服务」设置「允许观衡启停在线策略组」（`allow_group_control`）。新部署默认开启。关闭前先处理需要停止的在线策略，保存后重启 Guanheng Server。该开关仅控制观衡发起的启停操作，不会自动启动或停止策略，也不修改账号角色或 QMT Proxy 交易权限。

如使用自建的原生控制台账号，登录材料示例如下。使用与 WtMonSvr 策略组一致的 `group_id`。

```json
{
  "loginid": "operator",
  "password": "<本机 WtMonSvr 登录凭据>",
  "password_format": "console",
  "group_id": "strategy_group"
}
```

策略组登记以组 ID 为键。目录相对于“策略部署目录”，版本须与观衡 Web 清单一致。

```json
{
  "strategy_group": {
    "strategy_id": "dual_thrust_etf",
    "strategy_version": "v1",
    "directory": "wtpy_demos/cta"
  }
}
```

## QMT 接入

异机使用 CSR。先在“上游网关连接”选择用途并生成 CSR，将请求交给 QMT Proxy Manager 签发。通过可信渠道取得 CA 证书与独立核验的 CA SHA-256 指纹。填入签发证书、CA、公钥指纹、从观衡宿主实际访问的 Proxy DNS 名称和端口，再激活。Proxy 监听地址、网络允许访问来源和证书 SAN 在前置机配置。Guanheng Server 经 mTLS 核验 Proxy 角色与当前证书权利后更新本机连接。轮换时生成新 CSR、激活证书，并通过受管停止流程核对活动后重启相关服务。策略侧在线部署需要采用当前登记的策略连接路径。

同机可从已签发的 `client.json`、`ca.pem`、`client.pem`、`client.key` 目录接入，仍需核验 CA 指纹。三个用途分别使用独立密钥。Guanheng Server 仅在本机生成 SDK 所需的 `client.id` 及路径。可以用系统 ACL 和独立账户进一步限制各进程对凭据的访问。

## 行情采集

采集切换时在旧宿主关闭采集和自启，核对独占锁及 Writer 已退出。随后迁移 `work`、`history`、历史按日清单和归档回执。确认最后已归档日期后，在新宿主登记全推只读凭据和存储根目录。用 “行情采集” 观察采集、归档与缺数状态。

在「系统管理 → 行情采集」勾选「托管 QuoteFactory」，核对行情存储根目录、QMT 正式归档时间和自选采集清单。页面路径为 `/management?tab=collection`。页面显示「仅归档 QMT 日线、1 分钟线和 5 分钟线」，保存后 `collection.archive_tick` 固定为 `false`。初始化自动发现原生组件。缺少组件时按[构建说明](../../docs/wt-native-build.md)安装。

Windows 新部署在「行情存储根目录」填 `D:\market-data` 即可。程序和派生配置在工程的 `build/quote-factory`。下面以沪市 510300 为例核对文件。

| 想检查什么 | 相对行情存储根目录的路径 |
| --- | --- |
| 全推是否在采集 | `work/capture-status/YYYYMMDD.log` 中的 `data` 行 |
| 盘中分钟线是否生成 | `history/rt/min1/SSE/510300.dmb` 和 `history/rt/min5/SSE/510300.dmb` |
| 原生收盘是否完成 | `history/marker.ini`、`history/his/snapshot/YYYYMMDD.csv` 和实时子目录的清理结果 |
| 正式历史是否发布 | `history/qmt-archive-YYYYMMDD.json` 和 `history/his/{day,min1,min5}/SSE/510300.dsb` |

默认按全推连接的 `ListInstruments` 分页获取沪深股票和 ETF。要限缩范围，在「自选采集清单」填写 WT 合约表绝对路径。固定白名单需要自行更新，范围变更在下次生成交易日清单时生效。

15:05 起观衡请求策略退出。采集服务默认从 15:55 检查排空标记，未确认退出时提前停掉 QuoteFactory。原生 Writer 按自己的时间表清理缓存。次日符合自动恢复条件的组合用新进程启动，实盘组合重新核验账户与持仓。[收盘和次日启动](../../docs/specs/qmt-raw-bars-loader.md#收盘和次日启动)

遇到「清单待重试」或怀疑漏采，在工程根目录执行 `build\wtpy\Scripts\python.exe scripts\check-catalog.py <全推只读客户端的client.json路径>`。命令查询当前目录，显示沪深股票和 ETF 数量、排除日期及样例，不会改写已冻结的清单。对比当天 `work/manifests/YYYYMMDD.json` 的 `symbols` 和 `excluded` 时，注意自选范围和当天后续的证券目录变化。若报 `DATA_LOSS`，可在全推 Proxy 日志按 `ListInstruments` 查找失败批次。握手成功仅表示通道已连接，实际增量 Tick 计数见行情根目录下 `work/capture-status/YYYYMMDD.log` 的 `data` 行，计数在原生采集进程重启后重新开始。

采集服务启动先核对已发布的交易日历和全推 Proxy，定位上个交易日并按落盘进度恢复归档和复权因子。交易日按上海时间 08:00 开始冻结当日证券清单，09:00 至 15:00 期间满足启动条件即优先启动 QuoteFactory，补数随后分批续跑。QuoteFactory 使用原生 `statemonitor.yaml` 的 `proctime`，默认 `16:00`。当天收盘标记和缓存清理确认后，采集服务停止 QuoteFactory 子进程。`archive_time` 默认 `22:00`，已有部署沿用已保存的值。到时采集服务通过全推 Proxy 按当天清单查询 QMT 的日线、1 分钟线和 5 分钟线，发布正式 DSB。[采集与归档流程](../../docs/qmt-market-collection.md#采集服务启动与恢复)

盘中合成 K 线供策略实时读取。若 15:00 后才启动采集，服务在归档窗口核实没有活动 Writer 后查询同一批历史 K 线。在线实时 Tick 仍由业务 Proxy 推给策略。正式 HFT 逐笔回测需另备 Tick DSB。以前交易日的手工补数盘中也可排队执行。当天仍按 `archive_time` 归档，手工和自动归档由同一个采集服务串行执行。已发布日期可手工复核，进度保存在 `history/qmt-retry-YYYYMMDD.json`。QMT 返回空且正式 DSB 仍有旧记录时，回执会标记差异并保留原记录。手工区间任务进度、失败统计和差异样例记录在 `work/archive-range.json`。

“统一交易日历”使用包含 `source`、`version`、`calendar_coverage` 和 `calendar_weekday_closures` 的版本文件。沪深各自列出覆盖区间 `[首日, 末日]` 与工作日休市清单，使用整数 `YYYYMMDD`。在新版本日历上线前保留现有版本，以便核验历史采集。初始化在行情数据根下创建 `calendar/calendar.json` 与 `factors` 目录。更新、发布和回滚见[全推运行说明](../../docs/qmt-market-collection.md)。

## 停止与排查

受管进程启动失败或异常退出后，Guardian 默认从 2 秒开始指数退避，最长等待 5 分钟，随后继续重试。启动器或 Server 重启后继续使用已保存的等待时间。手工停止会取消自动重试。对于身份未能确认的已登记进程，Guardian 保留原登记，继续核对进程身份。

市场观察的“就绪”表示当前受管进程持续写入心跳。各数据源的更新时间和采集结果请在市场观察页查看。停止时先完成正在提交的数据，取消排队任务，未返回的外部请求最多再等 5 秒，迟到结果不会写入观察库。Windows 下同步回收观察进程派生的查询子进程。

若 WtMonSvr 不可达，请检查本机监控登录和服务状态。重新核对只刷新活动清单。停止超时后可以继续核对或恢复任务准入。Server 重启不会自动批准未完成的停止请求。

“日志与诊断”提供受管进程日志和诊断包。离线账户排查可单独使用工程 `src/QmtAdapters/examples/account_monitor.py`。应用路由、数据、日志、私有状态和端口均按部署管理。私有服务身份、票据和退出意图保存在系统用户状态目录。

## 离线模拟

在 Windows 上验证桌面操作时，请使用未占用的端口和空的测试目录。模拟窗口及其托盘菜单标有「模拟验证」，登录自启不可用。测试后从该图标右键退出。

```powershell
.\scripts\start-guanheng-manager.cmd --mock --root .\build\launcher-test --web-port 19120
```

在本机终端验证无界面模式可使用以下命令。

```sh
build/test-accounts-venv/bin/python -B scripts/guanheng_manager.py check
build/test-accounts-venv/bin/python -B scripts/guanheng_manager.py set-login --root /tmp/guanheng-mock --mock --username operator
build/test-accounts-venv/bin/python -B scripts/guanheng_manager.py serve --root /tmp/guanheng-mock --mock --headless --web-port 19120
```

仅在自己的浏览器打开打印的一次性入口。mock 使用独立部署目录和本机端口。Linux 后端可使用 `--headless`，由目标系统服务账户和 systemd 管理生命周期。原生 Linux 采集上线需先验证原生插件 ABI、动态库加载和落盘行为。
