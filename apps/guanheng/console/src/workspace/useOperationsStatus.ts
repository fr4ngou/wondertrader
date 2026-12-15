import { useQuery } from '@tanstack/react-query'
import { fetchOperations } from './operationsApi'

export function useOperationsStatus(enabled = true) {
  return useQuery({ queryKey: ['independent-operations'], queryFn: ({ signal }) => fetchOperations(signal),
    enabled, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    refetchInterval: q => q.state.data?.current_run !== undefined ? 5000
      : (q.state.data?.deployment !== undefined || q.state.data?.service_group || q.state.data?.native_wt_monitor) ? 15_000 : false })
}
