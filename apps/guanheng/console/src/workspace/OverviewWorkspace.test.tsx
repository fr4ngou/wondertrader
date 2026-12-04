import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import IndependentApp from './IndependentApp'
import fixture from './account-v2.fixture.json'
const emptyCatalog = {schema: 'guanheng.strategy-catalog.v1', scope: 'registered-definitions', read_only: true, strategies: [], running: []}

// 总览复用公开 DTO 与账户只读查询，覆盖来源禁用和已返回账户事实。
const clients: QueryClient[] = []
afterEach(() => { cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals() })
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  clients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/dashboard']}><IndependentApp /></MemoryRouter></QueryClientProvider>)
}
function capabilities(available: boolean) {
  return { read_only: true, features: {
    minute_chart: { available: false, reason: '行情未配置' },
    account: { available, reason: available ? null : '账户来源尚未开放', timeout_seconds: 15 },
  } }
}

test('账户能力关闭时总览独立读取运行策略，保留账户原因', async () => {
  const requests: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    requests.push(String(input))
    if (String(input) === '/v1/ui/strategy-catalog') return Response.json(emptyCatalog)
    if (String(input) === '/v1/ui/capabilities') return Response.json(capabilities(false))
    throw new Error('unexpected data source')
  }))
  mount()
  expect(await screen.findByRole('heading', { level: 1, name: '总览' }, { timeout: 5000 })).toBeInTheDocument()
  expect(screen.getByText('账户来源尚未开放')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled()
  expect(await screen.findByText('当前没有运行中的策略。')).toBeVisible()
  expect(screen.queryByRole('button', { name: /下单|撤单/ })).not.toBeInTheDocument()
  expect(requests.sort()).toEqual(['/v1/ui/capabilities', '/v1/ui/strategy-catalog'])
})

test('总览复用同一DTO2账户读取，保留真实资金字段、来源和未知项', async () => {
  const requests: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input); requests.push(url)
    if (url === '/v1/ui/strategy-catalog') return Response.json(emptyCatalog)
    if (url === '/v1/ui/capabilities') return Response.json(capabilities(true))
    if (url === '/v1/ui/account/overview') return Response.json(structuredClone(fixture))
    throw new Error('unexpected legacy source')
  }))
  mount()
  expect(await screen.findByRole('heading', { level: 1, name: '总览' }, { timeout: 5000 })).toBeInTheDocument()
  expect(await screen.findByTitle('123,456.789元')).toBeVisible()
  const amounts = within(screen.getByRole('region', { name: '账户金额' }))
  expect(amounts.getByRole('heading', { name: '总金额（元）' }).parentElement).toHaveTextContent('账户总资产')
  expect(amounts.getByRole('heading', { name: '总持仓金额（元）' }).parentElement).toHaveTextContent('未知')
  expect(screen.getByRole('heading', { name: '持仓记录' }).parentElement).toHaveTextContent('1')
  expect(screen.getByRole('link', { name: /资金与持仓/ })).toHaveAttribute('href', '/account')
  expect(await screen.findByText('当前没有运行中的策略。')).toBeVisible()
  expect(screen.queryByRole('button', { name: /下单|撤单/ })).not.toBeInTheDocument()
  expect([...requests].sort()).toEqual(['/v1/ui/capabilities', '/v1/ui/account/overview', '/v1/ui/strategy-catalog'].sort())
})
