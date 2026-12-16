import { createContext, useContext, useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchReadJson } from '../api'

export type Permission = { enabled: boolean; reason: string | null }
export type Permissions = Record<'watchlist' | 'backtest', Permission> & {
  strategy: Permission & { managed?: boolean }
  account: Permission & { direct?: boolean }
}
export type AccountContext = {
  scope_id: string | null
  trading_day: string | null
  status: 'ready' | 'unavailable'
  label: string
  environment: 'simulation' | 'live' | null
  observed_at: string
}
export type ResearchParameters = {
  strategy: string
  report: string
  instruments?: string[]
  benchmarks?: string[]
  slippage?: { value: number; unit: 'bps' | 'ticks' }
  start: string
  end: string
  values: Record<string, unknown>
}
export const accountContextKey = ['account-context'] as const

export function isTradingDay(value: unknown): value is string {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)
    && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().startsWith(value)
}

async function fetchAccountContext(signal: AbortSignal): Promise<AccountContext> {
  const data = await fetchReadJson<AccountContext>('/v1/ui/account/context', '账户来源', signal, 'status')
  if (!data || !['ready', 'unavailable'].includes(data.status)
    || (data.status === 'ready' ? typeof data.scope_id !== 'string' || !data.scope_id : data.scope_id !== null)
    || (data.trading_day !== null && !isTradingDay(data.trading_day))
    || typeof data.label !== 'string' || ![null, 'simulation', 'live'].includes(data.environment)
    || typeof data.observed_at !== 'string' || !Number.isFinite(Date.parse(data.observed_at))) {
    throw new Error('账户来源暂无法核验')
  }
  return data
}

/** 重新可见时先封存明细，直到轻量核验完成。 */
export function useAccountContext(enabled: boolean) {
  const [checkingFocus, setCheckingFocus] = useState(false)
  const query = useQuery({
    queryKey: accountContextKey, queryFn: ({ signal }) => fetchAccountContext(signal),
    enabled, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: 3000,
  })
  const verified = enabled && !query.isError && query.data?.status === 'ready' ? query.data : undefined
  const identity = verified?.scope_id ? JSON.stringify([verified.scope_id, verified.trading_day]) : null
  const [previous, setPrevious] = useState({ identity, generation: 0 })
  if (previous.identity !== identity) setPrevious({ identity, generation: previous.generation + 1 })
  const refetch = query.refetch
  useEffect(() => {
    if (!enabled) return
    let generation = 0
    function verify() {
      if (document.visibilityState === 'hidden') return
      const current = ++generation
      setCheckingFocus(true)
      void refetch().finally(() => { if (generation === current) setCheckingFocus(false) })
    }
    document.addEventListener('visibilitychange', verify)
    window.addEventListener('focus', verify)
    return () => {
      generation += 1
      document.removeEventListener('visibilitychange', verify)
      window.removeEventListener('focus', verify)
    }
  }, [enabled, refetch])
  return { account: checkingFocus ? undefined : verified, accountGeneration: previous.generation }
}

export const WorkspaceAccess = createContext<{
  permissions?: Permissions
  directAccount: boolean
  account?: AccountContext
  accountGeneration: number
  preferredStrategy?: string
  setPreferredStrategy?: (value: string) => void
  onlineResearch?: ResearchParameters
  setOnlineResearch?: (value?: ResearchParameters) => void
}>({ directAccount: false, accountGeneration: 0 })

export const useWorkspaceAccess = () => useContext(WorkspaceAccess)
