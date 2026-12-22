import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { ReadHttpError } from '../api'
import { accountKinds, fetchAccountOverview, type AccountGroup, type AccountKind, type AccountOverview } from './accountApi'
import { accountReadView, type AccountReadView } from './accountPresentation'
import type { Capabilities } from './IndependentApp'
import { accountContextKey, isTradingDay, useWorkspaceAccess } from './workspaceAccess'

const accountOverviewKey = ['independent-account-overview'] as const
const freshForMs = 3000
// 在服务端最后 500ms 的预读窗口内发起查询，留出往返时间，不延长新鲜期。
const refreshAheadMs = 300
const maximumAgeMs = 10_000
const retryMs = 900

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
  const scope = permissions?.account.enabled ? account?.scope_id : undefined
  const day = account?.trading_day
  const scopedKey = [...accountOverviewKey, scope ?? null, day ?? null, accountGeneration]
  const scoped = useQuery({
    queryKey: scopedKey,
    queryFn: async ({ signal }): Promise<ScopedRead | null> => {
      if (!scope) throw new AccountSourceChanged('等待核实账户来源')
      const sentAt = performance.now()
      const reverify = () => {
        if (!signal.aborted) void client.invalidateQueries({ queryKey: accountContextKey }, { cancelRefetch: false })
        return null
      }
      let current: AccountOverview
      try {
        current = await fetchAccountOverview(signal, capability?.timeout_seconds ?? 12)
      } catch (error) {
        if (error instanceof ReadHttpError && [401, 403].includes(error.status)) return reverify()
        throw error
      }
      const receivedAt = performance.now()
      const splitSettlement = current.status === 'partial'
        && accountKinds.some(k => current.groups[k].status === 'complete' && current.groups[k].trading_day === day)
      const dayMatches = (groupDay: string | null | undefined) =>
        groupDay === day || (splitSettlement && isTradingDay(groupDay) && groupDay <= day!)
      if (!day || accountKinds.some(kind => {
        const group = current.groups[kind]
        return group.source?.kind !== 'qmt_proxy_observation' || group.source.scope_id !== scope
          || group.source.environment !== account?.environment
          || (group.scope_id != null && group.scope_id !== scope)
          || (group.trading_day != null && !dayMatches(group.trading_day))
          || (group.status === 'complete' && (group.scope_id !== scope || !dayMatches(group.trading_day)))
      })) return reverify()
      // valid_for_ms 已扣除服务端排队和查询耗时。旧接口不提供耗时，保守扣除整次往返。
      const serverElapsed = current.schema_version === '3.0' ? current.server_elapsed_ms ?? 0 : 0
      const overhead = Math.max(0, receivedAt - sentAt - serverElapsed)
      const prior = client.getQueryData<ScopedRead | null>(scopedKey)
      const expires = { account: 0, position: 0, order: 0, deal: 0 }
      for (const kind of accountKinds) {
        const group = current.groups[kind]
        if (group.freshness === 'fresh' || group.freshness === 'stale') {
          const deadline = receivedAt + Math.min(group.valid_for_ms ?? 0, maximumAgeMs) - overhead
          const previous = prior?.current.groups[kind]
          // 同一旧批次再次命中时，较短的往返时间也不能推迟已公布的截止。
          expires[kind] = prior && group.received_at
            && previous?.received_at === group.received_at && previous.observed_at === group.observed_at
            ? Math.min(deadline, prior.expires[kind]) : deadline
        }
      }
      const changes = accountKinds.map(kind => {
        const freshRemaining = expires[kind] - receivedAt - (maximumAgeMs - freshForMs)
        return current.groups[kind].freshness === 'fresh' && freshRemaining > 0 ? freshRemaining - refreshAheadMs : retryMs
      })
      return { current, expires, refreshIn: Math.max(500, Math.min(freshForMs, ...changes)) }
    },
    enabled: directAccount && permissions?.account.enabled === true && Boolean(scope),
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    gcTime: 0,
    refetchInterval: q => q.state.status === 'error' ? retryMs : q.state.data?.refreshIn ?? retryMs,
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
      ? scoped.refetch({ cancelRefetch: false })
      : client.invalidateQueries({ queryKey: accountContextKey }),
  }
  return permissions?.account.enabled === false ? { ...legacy, data: undefined, refetch: () => Promise.resolve() } : legacy
}
