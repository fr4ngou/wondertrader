import { fetchReadJson } from '../api'
import { runStateNames, type CurrentRun } from './currentRun'

export type ProcessStatus = {
  state: string; label: string; reason: string; pid: number | null
  ready: boolean | null; pending: boolean | null; forced: boolean | null; error: string | null; action: string
}
type ServiceHealth = {
  name: string // 只读投影的公开服务名或组件名。
  state: 'ready' | 'degraded' | 'faulted' // 综合本次收据和存活检查的结果。
  ready: boolean // 仍可用的诊断降级项保持就绪。
  pid_alive: boolean | null // 本机查询结果，缺少 PID 或无法查询时为未知。
  issues: { code: string; label: string }[] // 受限原因码及对应的中文说明。
}
type ServiceGroup = {
  state: ServiceHealth['state'] | 'unavailable' // 清单或整组读取失败时不可用。
  services: (ServiceHealth & { components: ServiceHealth[] })[] // 各服务及其本代组件。
  faulted_services: string[] // 未能确认可用的服务名。
  degraded_services: string[] // 仍就绪但有诊断告警的服务名。
  counts: { total: number; ready: number; degraded: number; faulted: number } // 本轮互斥分类计数。
}
type NativeWtMonitor =
  | { state: 'unavailable' } // 本轮不能核实上游状态。
  | { state: 'available'; group_id: string; running: boolean | null // 上游调度器报告的策略组与进程状态。
      run_settings?: {strategy:string;entry:string;instruments:string[];benchmarks:string[];parameters:Record<string, unknown>} // WatchDog 当前启动参数快照。
      strategies: string[]; channels: string[]; portfolios?: { id: string; name: string; running: boolean | null }[] }

export type DeploymentStatus = {
  services: Partial<Record<'web' | 'collection' | 'wt_monitor' | 'observation', { state: string }>>
  gateways: Record<'business' | 'strategy' | 'fullpush', { state: string }>
  gateway_observed_at: string | null
}

export type OperationsStatus = {
  schema_version: 'guanheng.operations.v2'; read_only: true; observed_at: string
  current_run?: CurrentRun | null
  collection: ProcessStatus; host: ProcessStatus
  native_wt_monitor?: NativeWtMonitor // 仅在配置原版 WtMonSvr 时提供。
  deployment?: DeploymentStatus | null
  service_group?: ServiceGroup // 部署启用 WT 只读实例清单时提供。
  query: { state: 'unconfigured' | 'responding' | 'unavailable'; reason: string
    history_supported: boolean | null; snapshot_supported: boolean | null; source: string | null }
  telemetry: { source: string; available: boolean; status: string; latest_source_time_ms: number | null
    received_at: string | null; published_at: string | null; status_file_updated_at: string | null
    active: boolean | null; connected: boolean | null; generation: number | null; phase: string | null
    snapshot_age_seconds: number | null; received_ticks: number | null; pushed_ticks: number | null
    processed_ticks: number | null; native_subscribed: number | null; coverage: number | null
    missing_symbols: number | null; queue_depth: number | null; overflows: number | null; receiver_heartbeats: number | null
    reason: string; error: string | null; failure: { stage: string; exception_kind: string | null; winerror: number | null } | null }
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}
export function isProcessStatus(value: unknown): value is ProcessStatus {
  return object(value) && ['state', 'label', 'reason', 'action'].every(k => typeof value[k] === 'string')
    && ['ready', 'pending', 'forced'].every(k => value[k] === null || typeof value[k] === 'boolean')
    && (value.error === null || typeof value.error === 'string')
    && (value.pid === null || (Number.isSafeInteger(value.pid) && Number(value.pid) > 0))
}
const nullableBoolean = (v: unknown) => v === null || typeof v === 'boolean'
const nullableTime = (v: unknown) => v === null || (typeof v === 'string' && Number.isFinite(Date.parse(v)))
const nullableCount = (v: unknown) => v === null || (typeof v === 'number' && Number.isSafeInteger(v) && v >= 0)

function isHealth(v: unknown): boolean {
  return object(v) && typeof v.name === 'string' && ['ready', 'degraded', 'faulted'].includes(String(v.state))
    && typeof v.ready === 'boolean' && nullableBoolean(v.pid_alive) && Array.isArray(v.issues)
    && v.issues.every(i => object(i) && typeof i.code === 'string' && typeof i.label === 'string')
}
function isServiceGroup(v: unknown): boolean {
  if (!object(v) || !object(v.counts)) return false
  const counts = v.counts
  return ['unavailable', 'ready', 'degraded', 'faulted'].includes(String(v.state))
    && Array.isArray(v.services) && v.services.every(s => isHealth(s) && Array.isArray(s.components) && s.components.every(isHealth))
    && [v.faulted_services, v.degraded_services].every(a => Array.isArray(a) && a.every(n => typeof n === 'string'))
    && ['total', 'faulted', 'degraded', 'ready'].every(k => counts[k] !== null && nullableCount(counts[k]))
}

function isNativeWtMonitor(value: unknown): boolean {
  return object(value) && (value.state === 'unavailable' || (
    value.state === 'available' && typeof value.group_id === 'string' && nullableBoolean(value.running)
    && [value.strategies, value.channels].every(items => Array.isArray(items) && items.every(id => typeof id === 'string'))
    && (value.portfolios === undefined || Array.isArray(value.portfolios) && value.portfolios.every(item =>
      object(item) && typeof item.id === 'string' && typeof item.name === 'string' && nullableBoolean(item.running)))))
}

function isDeployment(value: unknown): boolean {
  const unit = (item: unknown) => object(item) && typeof item.state === 'string'
  return object(value) && object(value.services) && object(value.gateways) && nullableTime(value.gateway_observed_at)
    && Object.values(value.services).every(unit)
    && ['business', 'strategy', 'fullpush'].every(role => unit((value.gateways as Record<string, unknown>)[role]))
}

export async function fetchOperations(signal: AbortSignal): Promise<OperationsStatus> {
  const data = await fetchReadJson<unknown>('/v1/ui/operations/status', '系统状态', signal, 'status')
  if (!object(data) || data.schema_version !== 'guanheng.operations.v2' || data.read_only !== true
    || typeof data.observed_at !== 'string' || !Number.isFinite(Date.parse(data.observed_at))
    || !isProcessStatus(data.collection) || !isProcessStatus(data.host) || !object(data.query) || !object(data.telemetry)
    || (data.current_run != null && (!object(data.current_run) || (data.current_run.group_id !== null && typeof data.current_run.group_id !== 'string')
      || !Object.hasOwn(runStateNames, String(data.current_run.state))
      || !nullableTime(data.current_run.observed_at)))
    || (data.native_wt_monitor !== undefined && !isNativeWtMonitor(data.native_wt_monitor))
    || (data.deployment != null && !isDeployment(data.deployment))
    || (data.service_group !== undefined && !isServiceGroup(data.service_group))) {
    throw new Error('系统状态格式无效，请重新读取')
  }
  const q = data.query, t = data.telemetry
  if (!['unconfigured', 'responding', 'unavailable'].includes(String(q.state)) || typeof q.reason !== 'string'
    || (q.source !== null && !['QMT', '通达信'].includes(String(q.source)))
    || !nullableBoolean(q.history_supported) || !nullableBoolean(q.snapshot_supported)
    || typeof t.source !== 'string' || typeof t.reason !== 'string' || typeof t.status !== 'string' || typeof t.available !== 'boolean'
    || !nullableBoolean(t.active) || !nullableBoolean(t.connected)
    || ![t.received_at, t.published_at, t.status_file_updated_at].every(nullableTime)
    || ![t.latest_source_time_ms, t.received_ticks, t.pushed_ticks, t.processed_ticks, t.native_subscribed,
      t.coverage, t.missing_symbols, t.queue_depth, t.overflows, t.receiver_heartbeats, t.generation].every(nullableCount)
    || (t.latest_source_time_ms !== null && Number(t.latest_source_time_ms) > 8640000000000000)
    || (t.phase !== null && typeof t.phase !== 'string') || (t.error !== null && typeof t.error !== 'string')
    || !(t.snapshot_age_seconds === null || (typeof t.snapshot_age_seconds === 'number' && Number.isFinite(t.snapshot_age_seconds) && t.snapshot_age_seconds >= 0))
    || !(t.failure === null || (object(t.failure) && typeof t.failure.stage === 'string'
      && (t.failure.exception_kind === null || typeof t.failure.exception_kind === 'string') && nullableCount(t.failure.winerror)))) {
    throw new Error('系统状态格式无效，请重新读取')
  }
  return data as OperationsStatus
}
