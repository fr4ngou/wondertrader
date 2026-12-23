# HFT 策略配置与观衡接入

仓库的 [HFT 盘口示例](../strategies/wtpy_demos/hft/HftStraDemo.py) 使用 wtpy 的 `BaseHftStrategy`，在线由业务 QMT Proxy 接收 Tick 和交易回报。它默认在线使用沪深 300 ETF `SSE.ETF.510300`，随包回测使用 2021 年 1 月 4 日的 IF 逐笔样本。两种模式使用同一个策略类。本文也给出使用 ETF 正式逐笔数据回测的清单。

## 1. 策略类与 wtpy 回调

在 [现有清单](../strategies/wtpy_demos/hft/strategy.json) 中，`engine: "hft"` 选择 HFT 引擎，`entrypoint: "HftStraDemo:HftStraDemo"` 指向同目录的 `HftStraDemo.py` 及其中的同名类。新策略若把类写在 `strategy.py`，可用 `"entrypoint": "strategy:你的类名"`。

| wtpy 接口 | 示例用法 |
| --- | --- |
| `on_init`、`stra_sub_ticks(code)` | 注册策略要接收的证券 Tick。宿主装配业务 Parser 和交易插件 |
| `on_tick(context, stdCode, newTick)` | 读取最新价、买一卖一价与数量，比较盘口推算价与最新价，判断是否提交委托 |
| `on_channel_ready`、`on_channel_lost` | 更新交易连接状态。示例在通道未就绪时跳过下单 |
| `stra_get_position(code)`、`stra_get_position(code, True)`、`stra_get_undone(code)` | 查询总持仓、可用持仓和未完成量。在线 ETF 卖出前核对可卖份数 |
| `stra_buy(code, price, qty, usertag)`、`stra_sell(code, price, qty, usertag)` | 提交限价委托，保存返回的本地委托号列表。沪深现货按品种的最小交易单位校验 |
| `stra_cancel(localid)` | 按本策略记录的本地委托号撤单。受管在线按本实例逐笔撤单 |
| `on_entrust`、`on_order`、`on_trade` | 分别处理报单结果、委托状态和逐笔成交。策略在委托终态更新自己的在途记录 |

示例的 `expsecs` 是在途订单超过多少秒后尝试撤单，检查由后续 Tick 触发。`freq` 是两次入场尝试的最小间隔，`offset` 是限价相对最新成交价的跳数，单跳取品种的 `pricetick`。这套信号用于验证接口和订单流。当前在线 QMT 驱动覆盖沪深股票和 ETF，HFT 执行使用 `strict`，CTA 的分账模式不适用于 HFT。

## 2. 先跑仓库自带示例

从 PowerShell 执行。修改工程位置后，保留现有的 `hft_if` 清单即可。

```powershell
$repo = 'D:\wondertrader'
Set-Location $repo
$python = Join-Path $repo 'build\wtpy\Scripts\python.exe'
$strategyRoot = Join-Path $repo 'strategies'
& $python -B -m strategies.host backtest hft_if `
  --strategy-root $strategyRoot --start 2021-01-04 --end 2021-01-04
```

在观衡「回测记录 → 新建回测」也可以选择「盘口策略（在线股票 / ETF，回测 IF）」，保留默认日期。这个示例清单的 `market_data.backtest.mode` 是历史命名 `sample_csv`，实际 HFT 回放的是随包 [IF Tick DSB](../strategies/wtpy_demos/storage/bin/ticks/CFFEX.IF.HOT_tick_20210104.dsb)。

如要把同一个示例登记为在线组，在「系统管理 → WT 策略服务 → 受管策略组登记」把下面的条目合入已有 JSON。保存并重启 Guanheng Server 后，到「策略 → 运行控制与组合管理」用 `hft_etf_group` 新建组合，选择该盘口策略，在线标的填 `SSE.ETF.510300`。

```json
{
  "hft_etf_group": {
    "strategy_id": "hft_if",
    "strategy_version": "v1",
    "directory": "wtpy_demos/hft"
  }
}
```

将 [CTA 指南中的在线部署模板](etf-cta-strategy-guide.md#4-配置在线观察和本地仿真) 保存成 `strategies/wtpy_demos/hft/online.local.json`，填业务 Proxy 的 `client`、`source_id`、`binding_id`、`trade_route` 和本机 DLL 路径。HFT 共用这些配置。首次 `enable_execution: false`，核对交易通道及盘口日志，再在 `local_paper` 路由启用仿真委托。

```powershell
$deployment = Join-Path $strategyRoot 'wtpy_demos\hft\online.local.json'
$stateRoot = Join-Path $repo 'build\guanheng-manager'
& $python -B -m strategies.host run --group hft_etf_group `
  --strategy-root $strategyRoot --deployment $deployment --state-root $stateRoot
```

也可把 `--group hft_etf_group` 换成 `hft_if` 调试单实例。CLI 和观衡使用同一操作系统用户和状态目录，启动前先确认该策略组没有正在运行的进程。仿真重点核对委托、可卖量、成交后持仓和超时撤单。切到 QMT 柜台时，按 [实盘切换流程](etf-cta-strategy-guide.md#5-切换到-qmt-柜台实盘) 核对业务路由、账户绑定、写权限和启动前对账。

## 3. 使用自己的 ETF 逐笔数据回测

如果希望在线和回测都用同一只 ETF，可在 `strategies/etf_hft_demo/` 放自己的 `HftStraDemo.py` 或其他 `BaseHftStrategy` 实现。以下清单沿用现有示例的模块名、类名和参数，用实际文件名及类名替换即可。日期改成有逐笔归档的区间。

```json
{
  "schema_version": 2,
  "id": "etf_hft_demo",
  "version": "v1",
  "name": "ETF 盘口 HFT",
  "engine": "hft",
  "entrypoint": "HftStraDemo:HftStraDemo",
  "instruments": ["SSE.ETF.510300"],
  "fixed_instruments": true,
  "execution": {
    "multi_instance": false,
    "position_policy": "strict",
    "required_capabilities": ["quote_tick"]
  },
  "market_data": {
    "online": {
      "mode": "wt_local",
      "adjustment": "none",
      "require_complete": true
    },
    "backtest": {
      "mode": "wt_local",
      "adjustment": "none",
      "require_complete": true,
      "archive_tick": true,
      "start": "2026-12-07",
      "end": "2026-12-11"
    }
  },
  "parameters": {
    "expsecs": {"label": "委托超时（秒）", "type": "integer", "default": 5, "min": 1},
    "offset": {"label": "委托价格偏移（跳）", "type": "integer", "default": 0},
    "freq": {"label": "入场间隔（秒）", "type": "integer", "default": 10, "min": 1}
  }
}
```

正式回测需要交易日历覆盖区间，每个交易日提供 `<storage_root>/history/his/ticks/SSE/<YYYYMMDD>/510300.dsb`，文件内的交易日须与目录相符。行情采集的 22 点正式归档只发布 K 线 DSB，HFT 的 Tick DSB 需要另外准备。观衡选择「ETF 盘口 HFT」即可走正式回放。CLI 从当前生效的 `market_data.json` 取配置。

```powershell
$marketDataConfig = 'D:\wondertrader\build\guanheng-manager\config\<当前配置版本>\market_data.json'
& $python -B -m strategies.host backtest etf_hft_demo `
  --strategy-root $strategyRoot --market-data-config $marketDataConfig `
  --start 2026-12-07 --end 2026-12-11
```

在线登记这个新策略时，使用新组编号，把该组的 `strategy_id` 与 `directory` 都设为 `etf_hft_demo`，`strategy_version` 设为 `v1`，私有部署放到新策略目录。保持同一账户只有一个可写组运行。
