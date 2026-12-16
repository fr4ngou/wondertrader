import { useQuery } from '@tanstack/react-query'
import { fetchReadJson } from '../api'
import type { ReplaySample } from './ReplayProgress'

export const taskStates = {
  accepted: '已受理', running: '运行中', publishing: '正在发布结果', completed: '已完成',
  failed: '失败', cancelling: '正在取消', cancelled: '已取消', unknown: '待核实',
} as const
export type JobState = keyof typeof taskStates
export type Job = {
  key: string; state: JobState; strategy?: string; strategy_version?: string; accepted_at?: string
  progress?: ReplaySample; archived?: boolean; start?: string; end?: string; run_id?: string | null; message?: string
}

export function useBacktestTasks(filter: string, enabled: boolean, interval = 5000) {
  const query = filter ? '?' + new URLSearchParams({ state: filter }) : ''
  return useQuery({ queryKey: ['backtest-tasks', filter], enabled, retry: false, refetchInterval: interval,
    queryFn: async ({ signal }) => {
      const jobs = await fetchReadJson<Job[]>('/v1/ui/backtest-tasks' + query, '回测任务', signal, 'status')
      if (!Array.isArray(jobs) || jobs.some(job => !job || typeof job.key !== 'string' || !Object.hasOwn(taskStates, job.state))) {
        throw new Error('回测任务暂无法核实')
      }
      return jobs
    } })
}
