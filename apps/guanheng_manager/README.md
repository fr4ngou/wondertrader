# 观衡服务管理器

管理器仅监听 `127.0.0.1`。它托管观衡 Web、WtMonSvr、市场观察和 QuoteFactory，查看以上服务和上游 Proxy 的状态，并发布本机运行配置。策略启停仍由观衡 Web 经 WtMonSvr / WatchDog 办理。

## Windows x64

1. 按工程约定运行 `scripts\setup.cmd` 和 `scripts\build.cmd`。
2. 运行 `scripts\start-guanheng-manager.cmd`。托盘中的入口会使用 Edge 应用窗口或系统浏览器。也可用 `scripts\start-guanheng.cmd` 及 `scripts\start-wt-monitor.cmd` 请求管理器启动相应服务。
3. 在“观衡服务”和“WT 策略服务”检查解释器、策略部署目录和端口。在“系统设置”配置 Windows 登录自启。发布配置后，后续启动的服务使用新版本。

开发目录默认为 `build/guanheng-manager`。改用 `--root` 可设置另一套本机部署，记得给管理器和基础服务分配对应端口。现有独立 Web 配置仍可经原入口 `python -m guanheng_app --config <文件>` 用于手工排查。

准备 WtMonSvr 自己的工作目录、用户和策略组配置后，在管理器登记一个本机登录材料文件。使用与 WtMonSvr 策略组一致的 `group_id`。只有明确将 `allow_group_control` 设为 `true` 才允许该组的在线策略操作。策略清单和在线部署由策略自身维护。

```json
{
  "loginid": "operator",
  "password": "<本机 WtMonSvr 登录凭据>",
  "group_id": "strategy_group",
  "allow_group_control": false
}
```

策略组登记以组 ID 为键。目录相对于“策略部署目录”，版本须与观衡 Web 清单一致。市场观察配置的 `data_root` 指向管理器部署目录下的 `observations`，与 Web 同用一个观察库。

```json
{
  "strategy_group": {
    "strategy_id": "resonance_v1",
    "strategy_version": "resonance-regime-v1",
    "directory": "strategy_v1_wtpy"
  }
}
```

## QMT 接入

异机使用 CSR。先在“上游网关连接”选择用途并生成 CSR，将请求交给 QMT Proxy Manager 签发。通过可信渠道取得 CA 证书与独立核验的 CA SHA-256 指纹。填入签发证书、CA、公钥指纹、从观衡宿主实际访问的 Proxy DNS 名称和端口，再激活。Proxy 监听地址、网络允许访问来源和证书 SAN 在前置机配置。管理器经 mTLS 核验 Proxy 角色与当前证书权利后更新本机连接。轮换时生成新 CSR、激活证书，并通过受管停止流程核对活动后重启相关服务。策略侧在线部署需要采用当前登记的策略连接路径。

同机可从已签发的 `client.json`、`ca.pem`、`client.pem`、`client.key` 目录接入，仍需核验 CA 指纹。三个用途分别使用独立密钥。管理器仅在本机生成 SDK 所需的 `client.id` 及路径。可以用系统 ACL 和独立账户进一步限制各进程对凭据的访问。

## 行情采集

采集切换时在旧宿主关闭采集和自启，核对独占锁及 Writer 已退出。随后迁移 `work`、`history`、历史按日清单和归档回执。确认最后已归档日期后，在新宿主登记全推只读凭据和存储根目录。用 “行情采集” 观察采集、归档与缺数状态。

将 “原生 Writer 部署配置” 指向含以下字段的本机 JSON。Windows 默认构建输出为 `build/qmt-adapters/runtime`。该目录需要同版本的 QuoteFactory、WtDataStorage、ParserQmtProxy、QmtProxySdk 及其运行库。每日采集使用当日确认的沪深股票 / ETF 目录。补跑只使用历史交易日对应的清单。

```json
{
  "binaries": "D:/wondertrader/build/qmt-adapters/runtime",
  "data_helper": "D:/wondertrader/build/wtpy/Lib/site-packages/wtpy/wrapper/x64/WtDtHelper.dll",
  "archive_time": "16:00",
  "archive_tick": false
}
```

每天首次启动 Writer 前，管理器通过全推连接分页查询 `ListInstruments`，只有同版本完整目录才可发布。若只采一部分证券，可以在上面的 JSON 增加 `"contracts": "D:/wondertrader/build/contracts.json"` 作为本机白名单。固定白名单不会自动包含新股。变更订阅范围在下一交易日生成新清单时生效。

“统一交易日历”使用包含 `source`、`version`、`calendar_coverage` 和 `calendar_weekday_closures` 的版本文件。沪深各自列出覆盖区间 `[首日, 末日]` 与工作日休市清单，使用整数 `YYYYMMDD`。在新版本日历上线前保留现有版本，以便核验历史采集。构建默认生成 `build/calendar.json`，更新、发布和回滚见[全推运行说明](../../docs/qmt-market-collection.md)。

## 停止与排查

窗口关闭后管理器留在托盘。从“系统设置”或托盘发起完全退出。退出先暂停 Web 新任务准入，核对策略、回测与归档，再由操作者确认。活动期间可使用观衡 Web 停止已核实的策略或取消回测。若暂停后改变决定，在退出面板选择“恢复任务准入”。

“日志与诊断”提供受管进程日志和诊断包。离线账户排查可单独使用工程 `src/QmtAdapters/examples/account_monitor.py`。应用路由、数据、日志、私有状态和端口均按部署管理。私有服务身份、票据和退出意图保存在系统用户状态目录。

## 离线模拟

```sh
build/test-accounts-venv/bin/python -B scripts/guanheng_manager.py check
build/test-accounts-venv/bin/python -B scripts/guanheng_manager.py serve --root /tmp/guanheng-mock --mock --headless --port 0 --web-port 19120 --wt-port 19121 --show-ticket
```

仅在自己的浏览器打开打印的一次性入口。mock 使用独立部署目录和本机端口。Linux 后端可使用 `--headless`，由目标系统服务账户和 systemd 管理生命周期。原生 Linux 采集上线需先验证原生插件 ABI、动态库加载和落盘行为。
