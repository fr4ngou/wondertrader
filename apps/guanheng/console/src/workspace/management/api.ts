import { consoleFetch } from '../../sessionApi'
import { downloadInAndroid } from '../../nativeDownload'

export const services = { wt_monitor: 'WtMonSvr', observation: '市场观察', collection: 'QuoteFactory' }
export const roles = { business: '业务只读', fullpush: '全推只读', strategy: '策略交易' }
export type Service = keyof typeof services
export type Role = keyof typeof roles
export type Unit = { state: string; pid?: number; desired?: boolean; reason?: string; retry_in_seconds?: number }
export type Upstream = { state: string; active_trade_route?: string; rtt_ms?: number; clock_offset_ms?: number; reason?: string }
export type Status = {
  services: Record<Service, Unit>
  upstreams: Record<Role, Upstream>
  exit: { state: string; warning?: string }
  mock: boolean
}
export type Activity = {
  state: string
  remaining?: Service[]
  activity?: {
    web_unknown?: boolean; wt_unknown?: boolean; wt_running?: boolean; active_strategies?: unknown[]
    backtest_tasks?: unknown[]; archiving?: boolean; pending_operations?: unknown[]; complete?: boolean
  }
}
export type Settings = {
  version: number
  web_restart_required?: boolean
  config: {
    observation: { max_workers: number; request_timeout_sec: number; overlap_days: number; tasks: unknown }
    collection: { archive_time: string; archive_tick: boolean; contracts: string }
    storage_root: string; collection_enabled: boolean; wt_monitor_port: number; allow_group_control: boolean; strategy_root: string
    backtest_archive_root: string; strategies: unknown; autostart_services: Service[]
  }
}
export type Receipt = {
  day: string | number; state: string; retry?: boolean; in_progress?: boolean; interrupted?: boolean
  failures?: Record<string, string>; completed_count?: number; suspended_count?: number; no_data_count?: number; total_count?: number; updated_at?: string
  auto_retry_count?: number | null; auto_retry_limit?: number | null; next_auto_retry_at_ms?: number | null
  retained_on_empty_count?: number; retained_on_empty?: string[]
}
export const loginHint = '请重新登录观衡。'
export class SessionRequired extends Error {}

export function message(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试。'
}

async function request(path: string, method: string, data?: unknown, signal?: AbortSignal) {
  const headers: Record<string, string> = {}
  if (data !== undefined) headers['Content-Type'] = 'application/json'
  const response = await consoleFetch('/admin/api/' + path, {
    method, headers, body: JSON.stringify(data), mode: 'same-origin', credentials: 'same-origin', cache: 'no-store',
    redirect: 'error', signal,
  }).catch(() => { throw new Error('无法连接观衡服务端，请检查启动器中的运行状态。') })
  if (response.status === 401) throw new SessionRequired(loginHint)
  if (!response.ok) {
    const result = await response.json().catch(() => null)
    throw new Error(result?.detail || '管理请求失败，请检查服务状态。')
  }
  return response
}

export async function read<T>(path: string, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(10000)
  const response = await request(path, 'GET', undefined, signal ? AbortSignal.any([signal, timeout]) : timeout)
  if (!response.headers.get('content-type')?.includes('application/json')) throw new Error('当前服务未提供系统管理接口。')
  return response.json()
}

export async function change<T = unknown>(path: string, body: unknown = {}): Promise<T> {
  return (await request(path, path === 'config' ? 'PUT' : 'POST', body)).json()
}

export async function download(kind: 'config/export' | 'diagnostics') {
  if (downloadInAndroid('/admin/api/' + kind)) return
  const result = await request(kind, 'GET')
  const url = URL.createObjectURL(await result.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = kind === 'diagnostics' ? 'guanheng-manager-diagnostics.zip' : 'guanheng.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 3000)
}

export type Action = (run: () => Promise<string | void>) => Promise<void>
