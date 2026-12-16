import { useQuery } from '@tanstack/react-query'
import { read } from './api'
import type { DataRepair } from './types'

export type UpdateStatus = {
  scheduler: {
    enabled: boolean; state?: string; last_heartbeat?: string | null
    ant_bse_pb_enabled?: boolean; ant_indices_enabled?: boolean; ant_macro_enabled?: boolean
  }
  process?: { state: string; label: string; error?: string | null }
  schedule?: { timezone: string; times: string[] } | null
  runs?: { status: string; completed_at: string; execution_mode?: string; operation?: string; date?: string;
    error_code?: string; sources?: { source_id: string; status: string; latest_period?: string;
      loaded_period?: string; error_code?: string }[] }[]
  data_repair?: DataRepair | null
  data_repair_available?: boolean
}

export const repairActive = (job?: DataRepair | null) => job?.state === 'queued' || job?.state === 'running'
export const updateKey = ['observation', 'updates'] as const

export function useObservationUpdates(enabled = true) {
  return useQuery({ enabled, retry: false, queryKey: updateKey,
    queryFn: ({ signal }) => read<UpdateStatus>('updates', {}, signal),
    refetchInterval: query => repairActive(query.state.data?.data_repair) ? 2000 : 60000 })
}
