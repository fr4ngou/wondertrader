# 运行时安装、运维与回测手册

类型：操作手册。覆盖独立观衡包与系统候选包的校验安装、WonderTrader 日常运维、服务端口规划及原生策略回测查看入口。

## 独立观衡包校验与离线安装

前置环境：Windows x64 CPython 3.12（含 `pip`）与 `uv`；离线 wheel 已随包提供。每次安装必须使用全新 `$newRoot` 目录：

```powershell
& $python -I -B "$package/observer-install.py" verify --root $package --manifest-sha256 $manifestSha
& $python -I -B "$package/observer-install.py" install --root $package --manifest-sha256 $manifestSha --target $newRoot --python $python --uv $uv --seconds 300
```

- **成功判据**：命令返回码 0 且输出包含解释器、模块、SPA 目录及安装收据摘要；失败保留现场并换用新目录重试。
- **运行必填环境变量**（来自受控部署记录与外部目录，与实例目录互不包含）：
  - WT 状态关联：`GUANHENG_WT_STATUS_FILE`、`GUANHENG_WT_CONTROL_ID`、`GUANHENG_WT_INSTANCE_ID`、`GUANHENG_WT_CONFIGURATION_SHA256`、`GUANHENG_ACCOUNT_SOURCE`（`wt_strategy` 或 `wt_account_publication`）。
  - 行情与估值报价：`GUANHENG_MARKET_URL`、`GUANHENG_MARKET_TOKEN`、`GUANHENG_HISTORY_SEMANTICS=source`、`GUANHENG_POSITION_QUOTE_URL`、`GUANHENG_POSITION_QUOTE_TOKEN`。
  - 持久化外部目录：`GUANHENG_WATCHLIST_ROOT`（个人自选）、`GUANHENG_OBSERVATION_ROOT`（市场观察）、`GUANHENG_BACKTEST_ARCHIVE_ROOT`（正式回测归档）、`GUANHENG_LIVE_STRATEGY_HISTORY_ROOT`（独立策略观察历史，不得与自选目录重叠）。
- **启动与升降级**：
  ```powershell
  & "$newRoot/runtime/app/venv/Scripts/python.exe" -I -B -m guanheng_app --port 18143 --static-directory "$newRoot/payload/spa"
  ```
  升级安装到另一全新目录，正常停止旧观衡后切换新解释器与 SPA；回退只需切回旧目录运行，不改写外部自选与归档数据。

## 系统候选包校验与离线安装

从受信渠道核对压缩包 SHA256 与清单摘要后，执行解压、离线安装（`--link-mode copy`）与入口解析；`$targetRoot` 须为全新目录，安装调用受有限单调截止（`--deadline`）约束：

```powershell
python -B scripts/system-runtime.py extract --archive <ZIP> --archive-sha256 <ZIP_SHA> --manifest-sha256 <MANIFEST_SHA> --output <解压目录>
python -B <解压目录>/tools/scripts/system-runtime.py install --root <解压目录> --manifest-sha256 <MANIFEST_SHA> --target <新安装目录> --python <CPython312路径> --uv <uv路径> --deadline <单调时钟截止>
python -B <解压目录>/tools/scripts/system-runtime.py resolve --root <新安装目录> --installation-sha256 <安装返回SHA>
```

- **职责与边界**：安装器仅离线准备角色环境、解释器与扩展组件（含可选 `native_account`），不启动 QMT/执行进程，不触碰外部实例配置、账本与凭证；切换与回退均通过保留并排安装目录实现。

## 日常启停与工作台入口

- **服务解耦**：WonderTrader 执行与行情服务、市场观察更新调度器、观衡 Web 各自独立进程运行；重启或升级观衡不影响底层行情采集与实盘/模拟策略运行。
- **观衡 Web**。用安装环境的 Python 执行 `observer-web.py run --config <Web 配置>`。前台默认监听 `http://127.0.0.1:18143`，由 Ctrl+C 或外部服务管理器停止。独立部署使用一份 JSON，`host`、`port` 设置监听，`observation_root`、`wt_current_file`、`backtest_archive_root`、`watchlist_root`、`live_strategy_history_root` 分别连接对应数据，`static_directory` 指定前端目录，`log_file` 指定可选追加日志。相对路径以 JSON 文件所在目录为准。未写入 JSON 的设置沿用 `GUANHENG_*` 环境变量，监听可用 `GUANHENG_WEB_HOST` 和 `GUANHENG_WEB_PORT` 指定。
- **页面检查重点**：
  - **总览 / 账户**：核总资产、可用/冻结资金、持仓及委托/成交观察时间戳。
  - **行情 / 市场观察**：核数据来源末期、实际 K 线/记录条数、单位及空/过期降级提示。
  - **策略 / 回测**：通过显式策略与版本选择查看运行状态、目标记录及对应历史回测，不允许从展示页直接修改交易配置。

## 本机服务端口参考表

生产或隔离部署通过配置指定端口（默认本机 `127.0.0.1` 回环监听，避开系统动态排除端口区间）：

| 端口 | 服务职责 | 端口 | 服务职责 |
|---:|---|---:|---|
| `18143` | 观衡 Web 正式工作台 | `18150` | 报价查询服务 |
| `8081` | WonderTrader 回测查看器 `WtBtSnooper` | `18151` | 模拟账户只读通信 |
| `18130` | 行情历史与实时服务 | `18152` | 策略分析窗口读源 |
| `18136` | 全市场日线与基础资料查询 | `18153` | 日更批量读源 |
| `18148` | 模拟策略私有报价 | `18154` | 模拟交易与通信存储 |
| `18149` | 历史分钟/日线补齐传输 | `18155` | 公共证券名册读取 |

## 研究回测与查看

1. 策略日常开发、试参与历史对照默认从[策略目录](../../strategies/README.md)的 wtpy 入口运行 WonderTrader 回测引擎，结果保存在独立研究目录。
2. 启动独立 `WtBtSnooper`（默认端口 `8081`）或通过观衡已归档回测页面查看净值曲线、日末持仓与逐笔成交。
3. wtpy 回测可在启动时将 `--archive-root` 指向 Web 的 `backtest_archive_root`。运行结束并通过核验后，观衡按这次独立回执展示日末资金、逐笔成交以及实际归档的持仓、信号、平仓、策略决策和行情来源。研究工作目录保持独立。命令见[查看资金曲线和逐笔成交](qmt-proxy-wtpy.md#查看资金曲线和逐笔成交)。
