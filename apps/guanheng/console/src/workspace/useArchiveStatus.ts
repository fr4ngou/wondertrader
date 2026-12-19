import { useQuery } from '@tanstack/react-query'
import { fetchReadJson } from '../api'
import { isTradingDay } from './workspaceAccess'

export type ArchiveProgressData = {
  trading_day: string; in_progress: boolean; retry: boolean; history_only: boolean; interrupted?: boolean
  total_count: number; completed_count: number; pending_count: number; suspended_count?: number; no_data_count?: number; updated_at: string
}

type ArchiveStatus = {
  enabled: boolean; status: 'disabled' | 'unknown' | 'complete' | 'partial'
  trading_day: string | null; missing_count: number | null
  first_gap_day?: string | null; in_progress?: boolean; unverified?: boolean
  progress?: ArchiveProgressData | null
}

const count = (value: number) => Number.isSafeInteger(value) && value >= 0

function validProgress(progress: ArchiveProgressData) {
  return isTradingDay(progress.trading_day) && typeof progress.in_progress === 'boolean'
    && (progress.interrupted === undefined || typeof progress.interrupted === 'boolean')
    && typeof progress.retry === 'boolean' && typeof progress.history_only === 'boolean'
    && count(progress.total_count) && progress.total_count > 0
    && count(progress.completed_count) && count(progress.pending_count)
    && count(progress.suspended_count ?? 0) && count(progress.no_data_count ?? 0)
    && progress.completed_count + progress.pending_count + (progress.suspended_count ?? 0) + (progress.no_data_count ?? 0) <= progress.total_count
    && typeof progress.updated_at === 'string' && Number.isFinite(Date.parse(progress.updated_at))
}

async function readArchiveStatus(signal: AbortSignal) {
  const result = await fetchReadJson<ArchiveStatus>('/v1/ui/archive/status', '归档覆盖', signal, 'status')
  if (!result || typeof result.enabled !== 'boolean' || !['disabled', 'unknown', 'complete', 'partial'].includes(result.status)
    || (result.first_gap_day != null && !isTradingDay(result.first_gap_day))
    || (result.in_progress !== undefined && typeof result.in_progress !== 'boolean')
    || (result.unverified !== undefined && typeof result.unverified !== 'boolean')
    || (result.trading_day !== null && !isTradingDay(result.trading_day))
    || (result.missing_count !== null && !count(result.missing_count))
    || (result.progress != null && !validProgress(result.progress))) {
    throw new Error('归档覆盖暂无法核验')
  }
  return result
}

export function useArchiveStatus(enabled = true, live = false) {
  return useQuery({ queryKey: ['archive-status'], queryFn: ({ signal }) => readArchiveStatus(signal),
    enabled, retry: false, refetchInterval: query => live && query.state.data?.in_progress ? 5_000 : 30_000 })
}
