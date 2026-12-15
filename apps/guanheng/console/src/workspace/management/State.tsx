import type { ReactNode } from 'react'

const states: Record<string, string> = {
  ready: '就绪', stopped: '已停止', starting: '正在启动', stopping: '正在停止', unknown: '待核实',
  disabled: '未启用', degraded: '运行异常', waiting: '等待就绪', backoff: '等待重试', circuit_open: '已熔断',
  stop_timeout: '停止超时', unreachable: '不可达', unconfigured: '未接入', published: '已发布', pending: '待补数',
}

export function State({ state, children }: { state: string; children?: ReactNode }) {
  return <span className="mgmt-state" data-state={state}>{children ?? states[state] ?? '待核实'}</span>
}
