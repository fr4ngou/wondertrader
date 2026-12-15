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
  target_conflict?: boolean
  state: keyof typeof runStateNames
  observed_at: string | null
  strategy_id?: string | null
  strategy_version?: string | null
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
    last_market_at?: string | null; last_decision_at?: string | null; heartbeat_at?: string | null
  } | null
  last_report_at?: string | null
}

export function runLabel(run?: CurrentRun | null) {
  if (!run) return runStateNames.unknown
  const mode = run.execution_mode ?? run.report?.execution_mode
  return [run.strategy_id, runStateNames[run.state] ?? runStateNames.unknown, mode && executionModeNames[mode]]
    .filter(Boolean).join(' · ')
}

const evidenceLabels = {
  pending: '等待初始化', waiting: '等待中', ready: '已就绪', received: '已收到',
  evaluated: '已计算', skipped: '已跳过本轮', unverified: '待核实', lost: '连接已断开',
  identity_changed: '交易身份或进程已变化，需重新启动', failed: '失败',
}

export function runEvidence(value: unknown): string {
  if (value && typeof value === 'object' && 'state' in value) {
    if ('label' in value && typeof value.label === 'string' && value.label) return value.label
    value = value.state
  }
  return typeof value === 'string' && Object.hasOwn(evidenceLabels, value)
    ? evidenceLabels[value as keyof typeof evidenceLabels] : '待核实'
}
