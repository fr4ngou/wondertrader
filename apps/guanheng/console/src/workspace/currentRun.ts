export const runStateNames = {
  unregistered: '未登记', stopped: '已停止', starting: '启动中',
  awaiting_report: '进程已运行，等待策略信息', running: '运行中', unknown: '待核实', stopping: '停止中',
} as const

export const executionModeNames = {
  read_only: '仅观察', local_paper: '本地仿真执行', qmt_counter: '券商柜台执行',
} as const

export type ExecutionMode = keyof typeof executionModeNames
export type CurrentRun = {
  group_id: string | null
  run_id?: string | null
  launch_source?: 'cli' | 'watchdog' | 'scheduler' | null
  target_conflict?: boolean
  state: keyof typeof runStateNames
  observed_at: string | null
  strategy_id?: string | null
  strategy_version?: string | null
  last_error?: string | null
  settings?: {
    entry: string
    instruments: string[]
    benchmarks: string[]
    parameters: Record<string, unknown>
  } | null
  execution_mode?: ExecutionMode | null
  report?: {
    execution_mode?: ExecutionMode | null
    initialization?: unknown; market?: unknown; decision?: unknown; trade_channel?: unknown
    trade_channel_reason?: string | null
    last_market_at?: string | null; last_decision_at?: string | null; heartbeat_at?: string | null
  } | null
  last_report_at?: string | null
}

export function runLabel(run?: CurrentRun | null) {
  if (!run) return runStateNames.unknown
  const mode = run.execution_mode ?? run.report?.execution_mode
  const source = run.launch_source === 'cli' ? '命令行直跑' : null
  return [run.strategy_id, runStateNames[run.state] ?? runStateNames.unknown, mode && executionModeNames[mode], source]
    .filter(Boolean).join(' · ')
}

const evidenceLabels = {
  pending: '等待初始化', waiting: '等待中', ready: '已就绪', received: '已收到',
  evaluated: '已计算', skipped: '已跳过本轮', unverified: '待核实', lost: '连接已断开',
  identity_changed: '交易身份或进程已变化，需重新启动', failed: '失败',
  reduce_only: '只减仓', paused: '暂停发单',
}

const tradeChannelReasons = {
  cash_mismatch: '账户可用资金与分账不符',
  cash_unknown: '账户可用资金未知',
  pending_order: '有未结委托或命令结果待核对',
  reconciliation_failed: '账户或成交回报尚未核对通过',
  trading_day_changed: '交易日已切换，行情继续运行，交易通道等待重启对账',
}

export function tradeChannelLabel(report: CurrentRun['report']) {
  const value = report?.trade_channel
  const state = value && typeof value === 'object' && 'state' in value ? value.state : value
  const reason = report?.trade_channel_reason ?? (value && typeof value === 'object' && 'reason' in value ? value.reason : undefined)
  const detail = (state === 'reduce_only' || state === 'paused') && typeof reason === 'string' && Object.hasOwn(tradeChannelReasons, reason)
    ? tradeChannelReasons[reason as keyof typeof tradeChannelReasons] : null
  return [runEvidence(value), detail].filter(Boolean).join(' · ')
}

export function runEvidence(value: unknown): string {
  if (value && typeof value === 'object' && 'state' in value) {
    if ('label' in value && typeof value.label === 'string' && value.label) return value.label
    value = value.state
  }
  return typeof value === 'string' && Object.hasOwn(evidenceLabels, value)
    ? evidenceLabels[value as keyof typeof evidenceLabels] : '待核实'
}
