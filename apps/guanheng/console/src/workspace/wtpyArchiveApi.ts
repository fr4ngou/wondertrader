import type { Snapshot } from './StrategyLaunch'
import { fetchBacktestReadJson, tradingDate, type ArchiveEntry } from './backtestApi'
import { invalidBacktest, isObject } from './backtestV2'

export type NativeFund = {
  /** 原生日末日期 YYYYMMDD。 */ date: string
  /** 累计已实现盈亏。 */ closeprofit: string
  /** 持仓浮动盈亏。 */ positionprofit: string
  /** 含费用的累计净盈亏。 */ dynbalance: string
  /** 累计手续费。 */ fee: string
}
export type NativeTrade = {
  /** 原文件从零开始的行号，保持同分钟成交顺序。 */ index: number
  /** 交易日 YYYYMMDD。 */ date: string
  /** 原生成交时间 YYYYMMDDHHmm。 */ time: string
  /** WT 证券代码。 */ symbol: string
  /** 按多空与开平推导的买卖。 */ side: 'BUY' | 'SELL'
  /** 原生多空方向。 */ direction: string
  /** 原生开平。 */ action: string
  /** 原始价格、元。 */ price: string
  /** 原始成交量。 */ quantity: string
  /** 本笔手续费、元。 */ fee_cny: string
  /** 原生信号标签。 */ tag: string
  /** 原生 K 线序号文本。 */ barno: string | null
}
/** 联合账本对成员的归属；金额均为整数厘。 */
type Contribution = {
  /** 冻结时点目标。 */ signals?: MemberEvent[]
  /** 分配成交。 */ trades?: MemberEvent[]
  /** 剩余需求及原因。 */ exceptions?: MemberEvent[]
  /** 净贡献。 */ pnl: number
  /** 手续费。 */ fees: number
  /** 未成交股数。 */ unexecuted_qty: number
  /** 冲突股数。 */ conflict_qty: number
  /** 明确分配本金下的收益率。 */ return_pct?: number
}
/** 成员事件按回放时点展示，价格单位厘。 */
type MemberEvent = {
  /** 日期与时分。 */ time: number
  /** WT 标的。 */ code: string
  /** 目标股数。 */ target?: number
  /** 成交或拒绝股数。 */ quantity?: number
  /** 买一卖二。 */ side?: number
  /** 成交单价。 */ price?: number
  /** 未执行归因。 */ reason?: string
}
/** 联合任务的冻结输入和核对证据。 */
type Portfolio = Contribution & {
  /** 共享本金，厘。 */ initial: number
  /** 最终权益，厘。 */ equity: number
  /** 合单后的模拟委托。 */ orders: Record<string, unknown>[]
  /** 原始设置。 */ snapshot: Snapshot
  /** 最大回撤比例。 */ max_drawdown: number
  /** 成员归属。 */ members: Record<string, Contribution>
  /** 对账。 */ reconciliation: {
    /** 组合成交。 */ group_total_filled_qty: number
    /** 成员成交合计。 */ member_allocated_filled_qty: number
    /** 未分配差额。 */ residual: number
  }
}
/** 原生报告的共同数据。 */
type ReportValues = {
  /** 联合 CTA 专属明细。 */ portfolio?: Portfolio
  /** 已绑定完成收据的运行身份。 */ run_id: string
  /** 收据原始字节的摘要。 */ receipt_sha256: string
  /** 冻结策略的 ID 与版本。 */ strategy: { id: string; version: string }
  /** 历史读取通道。 */ source: string
  /** 原始初始本金、元。 */ initial_capital_cny: string | null
  /** 原生日末日期与扣费后总权益。 */ points: [string, string][]
  /** 按相同交易日排序的资金原值。 */ funds: NativeFund[]
  /** 原文件总行数、零基偏移和当前页。 */ trades: { total: number; offset: number; items: NativeTrade[] }
}

export const datasetLabels = { positions: '持仓', signals: '信号', closes: '平仓明细', decisions: '策略决策' } as const
export type Dataset = keyof typeof datasetLabels
export const datasetFields = {
  positions: { date: '交易日', code: '证券代码', volume: '持仓数量', closeprofit: '平仓盈亏', dynprofit: '浮动盈亏' },
  signals: { gentime: '信号时间', code: '证券代码', target: '目标仓位', sigprice: '信号价格', usertag: '标签' },
  closes: { code: '证券代码', direct: '方向', opentime: '开仓时间', openprice: '开仓价', closetime: '平仓时间',
    closeprice: '平仓价', qty: '数量', profit: '平仓盈亏', maxprofit: '最大浮盈', maxloss: '最大浮亏', totalprofit: '累计盈利',
    entertag: '开仓标签', exittag: '平仓标签', openbarno: '开仓 K 线序号', closebarno: '平仓 K 线序号' },
} as const
export const originLabels = { local_archive: '本地冻结归档', qmt_terminal: 'QMT 终端', local_csv: '本地 CSV', unspecified: '未记录' } as const

export type ReplayData = {
  period: 'tick' | 'm1' | 'm5' | 'd1'
  unmatched: number
  series: Record<string, { bars: [string, number, number, number, number][]; markers: Record<string, { buy: number; sell: number; first: number }> }>
}

export type WtpyReportV2 = ReportValues & {
  replay?: ReplayData
  trade_days?: Record<string, { buy: number; sell: number }>
  outcomes?: { side: 'ALL' | 'LONG' | 'SHORT'; wins: number; losses: number; flat: number; gross: string }[]
  /** 可附带独立明细表的展示协议。 */ schema: 'guanheng.wtpy-backtest-view.v2'
  /** 从原生 CSV 表头识别的引擎。 */ native_engine?: 'CTA' | 'HFT'
  /** 运行方声明的策略显示名称。 */ display_name: string
  /** 可核验的决策窗口和引擎身份。 */ configuration: {
    /** 首个决策分钟。 */ start: number
    /** 末个决策分钟。 */ end: number
    /** 本次 Porter 的 SHA-256。 */ porter_sha256: string | null
  }
  /** 行情和运行参数的可复核来源。 */ provenance: {
    /** 行情的实际来源。 */ kind: keyof typeof originLabels
    /** 行情快照 SHA-256，未记录为 null。 */ snapshot_sha256: string | null
    /** 历史行情复权方式。 */ adjustment: string
    /** 原始行情首日，YYYYMMDD。 */ history_start: number | null
    /** 原始行情末日，YYYYMMDD。 */ history_end: number | null
    /** 费率配置 SHA-256。 */ fees_sha256: string | null
    /** 策略声明可公开的运行参数。 */ parameters: Record<string, unknown>
    instruments?: string[]
    benchmarks?: string[]
    slippage?: { value: number; unit: 'bps' | 'ticks' }
  }
  /** 每份附件的记录数，未提供为 null，已提供的空文件为零。 */ datasets: Record<Dataset, number | null>
}

export type NativeReport = (ReportValues & {
  /** 仅有资金及成交的旧版归档。 */ schema: 'guanheng.wtpy-backtest-view.v1'
}) | WtpyReportV2

function validPortfolio(data: unknown) {
  if (!isObject(data) || !isObject(data.snapshot) || !isObject(data.members) || !isObject(data.reconciliation)
    || !Array.isArray(data.orders) || !data.orders.every(isObject)) return false
  const snapshot = data.snapshot
  if (typeof snapshot.strategy !== 'string' || typeof snapshot.strategy_version !== 'string'
    || !isObject(snapshot.parameters) || !Array.isArray(snapshot.members)
    || !snapshot.members.every(row => isObject(row) && typeof row.instance_name === 'string'
      && typeof row.strategy === 'string' && typeof row.strategy_version === 'string' && isObject(row.parameters))) return false
  const totals = data.reconciliation
  if (![data.initial, data.equity, data.pnl, data.max_drawdown, data.unexecuted_qty, data.conflict_qty,
    totals.group_total_filled_qty, totals.member_allocated_filled_qty, totals.residual].every(Number.isFinite)) return false
  return Object.values(data.members).every(row => isObject(row)
    && [row.pnl, row.fees, row.unexecuted_qty, row.conflict_qty].every(Number.isFinite)
    && (row.return_pct == null || Number.isFinite(row.return_pct))
    && [row.signals, row.trades, row.exceptions].every(events => events === undefined || (Array.isArray(events)
      && events.every(event => isObject(event) && typeof event.code === 'string' && Number.isFinite(event.time)
        && (event.reason === undefined || typeof event.reason === 'string')
        && [event.quantity, event.target, event.price].every(value => value === undefined || Number.isFinite(value))))))
}

function validReplay(data: unknown) {
  const count = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
  if (!isObject(data) || !['tick', 'm1', 'm5', 'd1'].includes(String(data.period)) || !count(data.unmatched)
    || !isObject(data.series) || !Object.keys(data.series).length) return false
  return Object.values(data.series).every(series => {
    if (!isObject(series) || !Array.isArray(series.bars) || !series.bars.length || !isObject(series.markers)) return false
    const dates = new Set<string>()
    for (const row of series.bars) {
      if (!Array.isArray(row) || row.length !== 5 || typeof row[0] !== 'string' || !nativeDate(row[0].slice(0, 8))
        || (data.period === 'd1' ? row[0].length !== 8 : !/^\d{12}$/.test(row[0])) || !row.slice(1).every(Number.isFinite)
        || dates.has(row[0])) return false
      dates.add(row[0])
    }
    return Object.entries(series.markers).every(([t, m]) => dates.has(t) && isObject(m) && [m.buy, m.sell, m.first].every(count))
  })
}

const isDigest = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
function validMetadata(data: Record<string, unknown>, entry: ArchiveEntry) {
  const p = data.provenance, c = data.configuration, sets = data.datasets
  return (data.replay === undefined || validReplay(data.replay)) && typeof data.display_name === 'string' && data.display_name.length > 0 && isObject(p) && isObject(c)
    && c.start === entry.configuration.start && c.end === entry.configuration.end && (isDigest(c.porter_sha256) || (['CTA', 'HFT'].includes(String(data.native_engine)) && c.porter_sha256 === null))
    && [p.instruments, p.benchmarks].every(list => list === undefined || Array.isArray(list)
      && list.length <= 128 && list.every(code => typeof code === 'string' && /^[A-Za-z0-9_+.@-]{1,80}$/.test(code)))
    && (p.slippage === undefined || isObject(p.slippage) && (p.slippage.unit === 'ticks' || p.slippage.unit === 'bps')
      && typeof p.slippage.value === 'number' && Number.isSafeInteger(p.slippage.value) && p.slippage.value >= 0)
    && typeof p.kind === 'string' && Object.hasOwn(originLabels, p.kind) && typeof p.adjustment === 'string'
    && [p.snapshot_sha256, p.fees_sha256].every(v => v === null || isDigest(v))
    && [p.history_start, p.history_end].every(v => v === null || tradingDate(v))
    && (data.trade_days === undefined || isObject(data.trade_days) && Object.entries(data.trade_days).every(([day, r]) =>
      nativeDate(day) && isObject(r) && [r.buy, r.sell].every(v => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0)))
    && (data.outcomes === undefined || Array.isArray(data.outcomes) && data.outcomes.length === 3 &&
      data.outcomes.every((r, i) => isObject(r) && r.side === ['ALL', 'LONG', 'SHORT'][i] && numericText(r.gross)
        && [r.wins, r.losses, r.flat].every(v => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0)))
    && isObject(p.parameters) && isObject(sets) && Object.keys(datasetLabels).every(k =>
      sets[k] === null || typeof sets[k] === 'number' && Number.isSafeInteger(sets[k]) && sets[k] >= 0)
}

const numericText = (v: unknown) => typeof v === 'string' && /^[+-]?\d+(?:\.\d*)?(?:e[+-]?\d+)?$/i.test(v) && Number.isFinite(Number(v))
const nativeDate = (v: unknown) => typeof v === 'string' && /^\d{8}$/.test(v) && tradingDate(Number(v))
export const TRADE_PAGE_SIZE = 50

/** 核对返回的收据、策略、日期与原始成交分页，避免切换报告串页。 */
export async function fetchWtpyArchive(entry: ArchiveEntry, offset: number, signal?: AbortSignal): Promise<NativeReport> {
  const params = new URLSearchParams({ receipt_sha256: entry.receipt_sha256, offset: String(offset), limit: String(TRADE_PAGE_SIZE) })
  const data = await fetchBacktestReadJson<unknown>(`/v1/ui/backtest/archive/${entry.run_id}/wtpy?${params}`, 'wtpy 回测归档', signal)
  if (!isObject(data) || !['guanheng.wtpy-backtest-view.v1', 'guanheng.wtpy-backtest-view.v2'].includes(String(data.schema)) || data.run_id !== entry.run_id
    || data.receipt_sha256 !== entry.receipt_sha256 || !entry.summary || !isObject(data.strategy)
    || data.strategy.id !== entry.summary.strategy.id || data.strategy.version !== entry.summary.strategy.version
    || data.initial_capital_cny !== entry.summary.initial_capital_cny || typeof data.source !== 'string' || !data.source
    || (data.portfolio !== undefined && !validPortfolio(data.portfolio))
    || (data.schema === 'guanheng.wtpy-backtest-view.v1' ? data.source !== 'qmt_proxy' : !validMetadata(data, entry))
    || !Array.isArray(data.points) || !Array.isArray(data.funds) || data.points.length !== entry.record_count
    || data.funds.length !== data.points.length || !isObject(data.trades)) return invalidBacktest()
  let previous = ''
  for (const [i, point] of data.points.entries()) {
    const fund = data.funds[i]
    if (!Array.isArray(point) || point.length !== 2 || !nativeDate(point[0]) || point[0] <= previous || !numericText(point[1])
      || !isObject(fund) || fund.date !== point[0] || ![fund.closeprofit, fund.positionprofit, fund.dynbalance, fund.fee].every(numericText)) return invalidBacktest()
    previous = point[0]
  }
  const { total, items } = data.trades
  if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < offset || data.trades.offset !== offset
    || !Array.isArray(items) || items.length !== Math.min(TRADE_PAGE_SIZE, total - offset)) return invalidBacktest()
  for (const [i, row] of items.entries()) {
    if (!isObject(row) || row.index !== offset + i || !nativeDate(row.date) || typeof row.time !== 'string' || !(data.native_engine === 'HFT' ? /^\d{17}$/ : /^\d{12}$/).test(row.time)
      || row.date !== row.time.slice(0, 8) || ![row.symbol, row.direction, row.action, row.tag].every(v => typeof v === 'string')
      || !['BUY', 'SELL'].includes(String(row.side)) || ![row.price, row.quantity, row.fee_cny].every(numericText)
      || !(data.native_engine === 'HFT' ? row.barno === null : typeof row.barno === 'string' && /^\d+$/.test(row.barno))) return invalidBacktest()
  }
  return data as NativeReport
}


export function tableFields(dataset: Exclude<Dataset, 'decisions'>, hft: boolean) {
  if (hft && dataset === 'signals') return { time: '信号时间', action: '成交变动', position: '持仓', price: '价格' }
  if (hft && dataset === 'closes') {
    const { openbarno, closebarno, ...fields } = datasetFields.closes
    return fields
  }
  return datasetFields[dataset]
}

/** 核对明细归属及页边界，再按原始顺序返回；空附件毋须发起读取。 */
export async function fetchWtpyRows(entry: ArchiveEntry, dataset: Dataset, total: number, offset: number, limit: number, signal?: AbortSignal, hft = false) {
  const params = new URLSearchParams({ receipt_sha256: entry.receipt_sha256, offset: String(offset), limit: String(limit) })
  const response = await fetchBacktestReadJson<unknown>(`/v1/ui/backtest/archive/${entry.run_id}/wtpy/${dataset}?${params}`, datasetLabels[dataset], signal)
  if (!isObject(response) || response.run_id !== entry.run_id || response.receipt_sha256 !== entry.receipt_sha256
    || response.dataset !== dataset || response.total !== total || response.offset !== offset || !Array.isArray(response.items)
    || response.items.length !== Math.min(limit, total - offset)) return invalidBacktest()
  return response.items.map((item: unknown) => {
    if (!isObject(item) || dataset !== 'decisions' && !Object.keys(tableFields(dataset, hft)).every(key => typeof item[key] === 'string')) return invalidBacktest()
    return item
  })
}
