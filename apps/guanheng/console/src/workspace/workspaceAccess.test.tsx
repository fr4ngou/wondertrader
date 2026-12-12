import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, test, vi } from 'vitest'
import { accountContextKey, useAccountContext, WorkspaceAccess, type Permissions } from './workspaceAccess'
import { useAccountReadView } from './useAccountReadView'
import { accountKinds } from './accountApi'
import fixture from './account-v2.fixture.json'

const permissions: Permissions = {
  account: { enabled: true, reason: null, direct: true }, watchlist: { enabled: false, reason: null },
  backtest: { enabled: true, reason: null }, strategy: { enabled: false, reason: null },
}
const scopeA = 'a'.repeat(32)
const scopeB = 'b'.repeat(32)
const day = '2026-12-01'
const time = '2026-12-01T02:00:00Z'

function overview(scope: string, tradingDay: string, total: number, valid = 10_000) {
  const current = structuredClone(fixture)
  current.groups.account.rows[0].fields.total_asset.value = total
  return { ...current, schema_version: '3.0', runtime_state: 'ready', observed_at: time,
    groups: Object.fromEntries(accountKinds.map(kind => [kind, { ...current.groups[kind],
      source: { kind: 'qmt_proxy_observation', scope_id: scope, environment: 'simulation' },
      request_id: null, execution_started_at: null, execution_finished_at: null, result_sha256: null,
      scope_id: scope, trading_day: tradingDay, received_at: time, published_at: time, observed_at: time,
      valid_for_ms: valid, freshness: valid > 7000 ? 'fresh' : 'stale', revision: 1,
    }])) }
}
function context(scope: string | null, tradingDay: string | null = day) {
  return { scope_id: scope, trading_day: tradingDay, status: scope ? 'ready' : 'unavailable',
    label: '本地仿真', environment: 'simulation', observed_at: time }
}
function Funds() {
  const view = useAccountReadView({ available: true, reason: null })
  return <><output aria-label="资金">{view.data?.current.groups.account.rows[0]?.fields.total_asset.value ?? '未知'}</output>
    <output aria-label="最新资金">{view.data?.complete.account?.rows[0]?.fields.total_asset.value ?? '未知'}</output>
    <button type="button" onClick={() => void view.refetch()}>刷新</button></>
}
function App() {
  const facts = useAccountContext(true)
  return <WorkspaceAccess.Provider value={{ directAccount: true, permissions, ...facts }}><Funds /></WorkspaceAccess.Provider>
}
const clients: QueryClient[] = []
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  render(<QueryClientProvider client={client}><App /></QueryClientProvider>)
  return client
}
afterEach(() => { cleanup(); clients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals() })

test('来源跨交易日切换后清除当前值，迟到的旧请求不能恢复旧资金', async () => {
  let tradingDay = day
  let scope = scopeA
  let read = 0
  let late!: (response: Response) => void
  let next!: (response: Response) => void
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/context')) return Response.json(context(scope, tradingDay))
    read += 1
    if (read === 1) return Response.json(overview(scopeA, day, 100))
    if (read === 2) return new Promise<Response>(resolve => { late = resolve })
    return new Promise<Response>(resolve => { next = resolve })
  }))
  const client = mount()
  expect(await screen.findAllByText('100')).toHaveLength(2)
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  await waitFor(() => expect(late).toBeTypeOf('function'))
  tradingDay = '2026-12-02'
  scope = scopeB
  await act(async () => { await client.refetchQueries({ queryKey: accountContextKey }) })
  await waitFor(() => expect(screen.getByLabelText('资金')).toHaveTextContent('未知'))
  await act(async () => { late(Response.json(overview(scopeA, day, 233))) })
  expect(screen.getByLabelText('资金')).toHaveTextContent('未知')
  await waitFor(() => expect(next).toBeTypeOf('function'))
  await act(async () => { next(Response.json(overview(scopeB, tradingDay, 900))) })
  expect(await screen.findAllByText('900')).toHaveLength(2)
})

test('恢复焦点先核验来源，待核验期间移除现有数据', async () => {
  let repeat = false
  let focused!: (response: Response) => void
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/context')) {
      if (repeat) return new Promise<Response>(resolve => { focused = resolve })
      return Response.json(context(scopeA))
    }
    return Response.json(overview(scopeA, day, 100))
  }))
  mount()
  expect(await screen.findAllByText('100')).toHaveLength(2)
  repeat = true
  fireEvent(window, new Event('focus'))
  expect(screen.getByLabelText('资金')).toHaveTextContent('未知')
  await act(async () => { focused(Response.json(context(null, null))) })
  expect(screen.getByLabelText('资金')).toHaveTextContent('未知')
})

test('可见旧值保留到有效期结束，且始终排除出当前汇总', async () => {
  let first = true
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/context')) return Response.json(context(scopeA))
    if (!first) return Response.json({}, { status: 503 })
    first = false
    return Response.json(overview(scopeA, day, 100, 300))
  }))
  mount()
  expect(await screen.findByText('100')).toHaveAccessibleName('资金')
  expect(screen.getByLabelText('最新资金')).toHaveTextContent('未知')
  await waitFor(() => expect(screen.getByLabelText('资金')).toHaveTextContent('未知'))
})
