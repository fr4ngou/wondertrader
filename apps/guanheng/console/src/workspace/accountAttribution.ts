import { fetchReadJson } from '../api'
import { accountSecuritySymbol } from './marketAccountFacts'
import type { AccountRow } from './accountApi'

type AttributionRecord = { run_id: string; symbol: string; broker_order_id: string; execution_id: string | null }
export type AccountAttribution = {
  scope_id: string | null; trading_day: string | null
  status: 'unavailable' | 'partial' | 'complete'; records: AttributionRecord[]; reason: string | null
}

export async function fetchAttribution(signal: AbortSignal) {
  const data = await fetchReadJson<AccountAttribution>('/v1/ui/account/attribution', '账户成交归属', signal)
  if (!data || !['unavailable', 'partial', 'complete'].includes(data.status) || !Array.isArray(data.records)
    || data.records.some(row => !row || ![row.run_id, row.symbol, row.broker_order_id].every(part => typeof part === 'string' && part.length)
      || (row.execution_id !== null && typeof row.execution_id !== 'string'))) throw new Error('账户归属信息暂无法核验')
  return data
}

export function attributionMatcher(records: AccountAttribution['records']) {
  const index = new Map<string, AttributionRecord[]>()
  for (const record of records) {
    const key = JSON.stringify([record.symbol, record.broker_order_id])
    const previous = index.get(key)
    if (previous) previous.push(record)
    else index.set(key, [record])
  }
  return (row: AccountRow, kind: 'order' | 'deal') => {
    const order = row.identity.m_strOrderSysID?.trim()
    const symbol = accountSecuritySymbol(row)
    if (!order || !symbol) return undefined
    const execution = row.identity.m_strTradeID?.trim()
    const records = index.get(JSON.stringify([symbol, order])) ?? []
    const runs = new Set(records.filter(record =>
      kind === 'order' || record.execution_id === null || record.execution_id === execution).map(record => record.run_id))
    return runs.size === 1 ? runs.values().next().value : undefined
  }
}
