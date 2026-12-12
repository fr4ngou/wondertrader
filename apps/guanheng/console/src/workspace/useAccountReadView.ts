import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { accountKinds, fetchAccountOverview, type AccountGroup, type AccountKind, type AccountOverview } from './accountApi'
import { accountReadView, type AccountReadView } from './accountPresentation'
import type { Capabilities } from './IndependentApp'
import { accountContextKey, useWorkspaceAccess } from './workspaceAccess'

const accountOverviewKey = ['independent-account-overview'] as const
const freshForMs = 3000
const maximumAgeMs = 10_000

type ScopedRead = {
  current: AccountOverview
  refreshIn: number
  expires: Record<AccountKind, number>
}

class AccountSourceChanged extends Error {}

function timedGroups(data: ScopedRead): AccountReadView {
  const complete: AccountReadView['complete'] = {}
  const now = performance.now()
  const groups = { ...data.current.groups } as Record<AccountKind, AccountGroup>
  for (const kind of accountKinds) {
    const group = groups[kind]
    if (group.status !== 'complete') continue
    const remaining = data.expires[kind] - now
    if (remaining <= 0) {
      groups[kind] = { ...group, status: 'unavailable', freshness: 'unavailable', rows: [], reason: '账户数据已过期，正在重新核实。' }
    } else if (group.freshness === 'fresh' && remaining > maximumAgeMs - freshForMs) {
      complete[kind] = group
    } else {
      groups[kind] = { ...group, freshness: 'stale' }
    }
  }
  const status = accountKinds.every(kind => groups[kind].status === 'complete') ? 'complete'
    : accountKinds.some(kind => groups[kind].status === 'complete') ? 'partial' : 'unavailable'
  const reason = data.current.status === status ? data.current.reason : '部分账户数据已过期；请查看各项数据时间。'
  return {
    current: { ...data.current, status, reason, groups } as AccountOverview,
    scope: groups.account.scope_id ?? null,
    complete,
  }
}

/** 行情和账户共用当前授权范围、交易日与分项有效期。 */
export function useAccountReadView(capability?: Capabilities['features'][string]) {
  const client = useQueryClient()
  const { directAccount, account, permissions, accountGeneration } = useWorkspaceAccess()
  const legacy = useQuery({
    queryKey: accountOverviewKey,
    queryFn: async ({ signal }) => {
      const current = await fetchAccountOverview(signal, capability?.timeout_seconds ?? 30)
      if (accountKinds.some(kind => current.groups[kind].scope_id != null)) throw new AccountSourceChanged('请先核验账户查询权限与当前来源。')
      return accountReadView(current, client.getQueryData<AccountReadView>(accountOverviewKey))
    },
    enabled: !directAccount && permissions?.account.enabled !== false && capability?.available === true, retry: false, refetchInterval: 15_000,
    refetchOnWindowFocus: false, refetchOnReconnect: false,
  })
  const scope = account?.scope_id
  const day = account?.trading_day
  const scoped = useQuery({
    queryKey: [...accountOverviewKey, scope ?? null, day ?? null, accountGeneration],
    queryFn: async ({ signal }): Promise<ScopedRead> => {
      if (!scope) throw new AccountSourceChanged('等待核实账户来源')
      const sentAt = performance.now()
      const current = await fetchAccountOverview(signal, 10)
      const receivedAt = performance.now()
      if (!day || accountKinds.some(kind => {
        const group = current.groups[kind]
        return (group.scope_id != null && group.scope_id !== scope)
          || (group.trading_day != null && group.trading_day !== day)
          || (group.status === 'complete' && (group.scope_id !== scope || group.trading_day !== day))
      })) {
        void client.invalidateQueries({ queryKey: accountContextKey }, { cancelRefetch: false })
        if (day) throw new AccountSourceChanged('账户来源或交易日变化，正在重新核实。')
      }
      const expires = { account: 0, position: 0, order: 0, deal: 0 }
      for (const kind of accountKinds) {
        const group = current.groups[kind]
        if (group.freshness === 'fresh' || group.freshness === 'stale') {
          expires[kind] = sentAt + Math.min(group.valid_for_ms ?? 0, maximumAgeMs)
        }
      }
      const changes = accountKinds.flatMap(kind => {
        const remaining = expires[kind] - receivedAt
        if (remaining <= 0) return []
        const freshRemaining = remaining - (maximumAgeMs - freshForMs)
        return [current.groups[kind].freshness === 'fresh' ? freshRemaining : remaining]
      })
      return { current, expires, refreshIn: Math.max(500, Math.min(freshForMs, ...changes)) }
    },
    enabled: directAccount && permissions?.account.enabled === true && Boolean(scope),
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    refetchInterval: q => q.state.status === 'error' ? freshForMs : q.state.data?.refreshIn ?? freshForMs,
  })
  const [, redraw] = useState(0)
  useEffect(() => {
    if (!directAccount || !scoped.data || !day) return
    const now = performance.now()
    const deadlines = Object.values(scoped.data.expires).flatMap(at => [at, at - (maximumAgeMs - freshForMs)])
      .filter(at => at > now)
    const timers = deadlines.map(at => window.setTimeout(() => redraw(value => value + 1), at - now + 1))
    return () => timers.forEach(timer => window.clearTimeout(timer))
  }, [day, directAccount, scoped.data])
  const safeToShow = scope && day && !(scoped.error instanceof AccountSourceChanged)
  if (directAccount) return {
    ...scoped, data: safeToShow && scoped.data ? timedGroups(scoped.data) : undefined,
    refetch: () => scope && permissions?.account.enabled === true
      ? scoped.refetch()
      : client.invalidateQueries({ queryKey: accountContextKey }),
  }
  return permissions?.account.enabled === false ? { ...legacy, data: undefined, refetch: () => Promise.resolve() } : legacy
}
