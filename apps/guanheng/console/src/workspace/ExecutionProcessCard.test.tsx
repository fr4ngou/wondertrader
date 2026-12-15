import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import OperationsWorkspace from './OperationsWorkspace'
import { operationsFixture } from './operations.fixture'
import type { WtInstances } from './wtInstancesApi'

const clients: QueryClient[] = []
afterEach(() => { cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals() })

test('通过实例读取执行配置，读取失败标明上次配置，恢复后采用新值；只发送 GET', async () => {
  const requests: string[] = []
  let round = 0
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    requests.push(`${init?.method ?? 'GET'} ${url}`)
    if (url === '/v1/ui/operations/status') return Response.json(operationsFixture)
    if (url !== '/v1/ui/wt-instances') throw new Error('unexpected endpoint')
    round++
    if (round === 2) return Response.json({}, { status: 503 })
    const payload: WtInstances = { schema_version: 'guanheng.wt-instances.v1', read_only: true,
      observed_at: '2026-10-30T01:00:02Z', instances: [{
        scope_id: 'a'.repeat(64), label: '测试实例', state: 'available', reason: '测试发布', published_at: '2026-10-30T01:00:00Z',
        runtime: { state: 'ready', label: '已就绪', ready: true, components: [{
          name: 'execution', display_name: '策略执行', state: 'ready', label: '已就绪', ready: true, pending: false, forced: false,
          execution_control: { state: 'available', writes_enabled: round === 1, label: round === 1 ? '开启' : '关闭' },
        }] },
      }] }
    return Response.json(payload)
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); clients.push(client)
  render(<QueryClientProvider client={client}><OperationsWorkspace /></QueryClientProvider>)
  const card = await screen.findByRole('region', { name: '测试实例运行状态' })
  expect(card).toHaveTextContent('WT 下单开关：开启')
  const refresh = screen.getByRole('button', { name: '重新读取状态' })
  await waitFor(() => expect(refresh).toBeEnabled())
  fireEvent.click(refresh)
  expect(await screen.findByRole('alert')).toHaveTextContent('WT运行状态读取失败')
  expect(card).toHaveTextContent('当前未知（上次配置：开启）')
  await waitFor(() => expect(refresh).toBeEnabled())
  fireEvent.click(refresh)
  await waitFor(() => expect(card).toHaveTextContent('WT 下单开关：关闭'))
  expect([...new Set(requests)].sort()).toEqual(['GET /v1/ui/operations/status', 'GET /v1/ui/wt-instances'])
  expect(round).toBe(3)
})
