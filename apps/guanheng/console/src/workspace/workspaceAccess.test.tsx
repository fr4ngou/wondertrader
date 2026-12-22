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

function overview(scope: string, tradingDay: string, total: number, valid = 10_000, receivedAt = time) {
  const current = structuredClone(fixture)
  current.groups.account.rows[0].fields.total_asset.value = total
  return { ...current, schema_version: '3.0', runtime_state: 'ready', observed_at: receivedAt,
    groups: Object.fromEntries(accountKinds.map(kind => [kind, { ...current.groups[kind],
      source: { kind: 'qmt_proxy_observation', scope_id: scope, environment: 'simulation' },
      request_id: null, execution_started_at: null, execution_finished_at: null, result_sha256: null,
      scope_id: scope, trading_day: tradingDay, received_at: receivedAt, published_at: receivedAt, observed_at: receivedAt,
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

test('总览保留同一账户尚未过期的浮动盈亏，切换账户或交易日立即清除', async () => {
  const { MemoryRouter } = await import('react-router-dom')
  const { default: AccountWorkspace } = await import('./AccountWorkspace')
  const client = new QueryClient()
  clients.push(client)
  const emptyPositions = (scope: string, tradingDay: string, receivedAt = time) => {
    const result = overview(scope, tradingDay, 100, 10_000, receivedAt)
    result.groups.position.rows.length = 0
    Object.assign(result.groups.account.rows[0].fields, {
      float_profit: { availability: 'unknown', value: null, reason: '来源未提供该字段' },
    })
    return result
  }
  let finish!: (result: Response) => void
  let requestStartedAt = 0
  const fetchMock = vi.fn(async (path: string) => {
    if (!path.endsWith('/account/overview')) return Response.json({}, { status: 503 })
    requestStartedAt = performance.now()
    return new Promise<Response>(resolve => { finish = resolve })
  })
  vi.stubGlobal('fetch', fetchMock)
  vi.useFakeTimers()
  try {
    const view = (scope: string, tradingDay: string, accountGeneration: number) =>
      <QueryClientProvider client={client}><MemoryRouter><WorkspaceAccess.Provider value={{
        directAccount: true, permissions, accountGeneration,
        account: { ...context(scope, tradingDay), status: 'ready', environment: 'simulation' },
      }}><AccountWorkspace view="overview" capability={{ available: true, reason: null }} />
      </WorkspaceAccess.Provider></MemoryRouter></QueryClientProvider>
    const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    const profit = () => screen.getByRole('heading', { name: '浮动盈亏（元）' }).parentElement
    const mounted = render(view(scopeA, day, 1))
    await act(async () => { finish(Response.json(emptyPositions(scopeA, day))) })
    await advance(20)
    expect(profit()).toHaveTextContent('0按持仓汇总')

    await advance(3100)
    expect(profit()).toHaveTextContent('0按持仓汇总')
    expect(screen.queryByText(/(数据|资金)延迟/)).toBeNull()
    await advance(6800)
    expect(profit()).toHaveTextContent('0按持仓汇总')
    await advance(100)
    expect(profit()).toHaveTextContent('未知')

    await act(async () => {
      const refreshed = emptyPositions(scopeA, day, '2026-12-01T02:00:10Z')
      finish(Response.json({ ...refreshed, server_elapsed_ms: Math.floor(performance.now() - requestStartedAt) }))
    })
    await advance(20)
    expect(profit()).toHaveTextContent('0按持仓汇总')
    const nextDay = '2026-12-02'
    mounted.rerender(view(scopeA, nextDay, 2))
    expect(profit()).toHaveTextContent('未知')
    const settling = emptyPositions(scopeA, nextDay)
    settling.status = 'partial'
    settling.groups.position.trading_day = day
    await act(async () => { finish(Response.json(settling)) })
    await advance(20)
    expect(screen.getByTitle('100元')).toBeVisible()
    expect(profit()).toHaveTextContent('未知')
    await advance(2900)
    await act(async () => { finish(Response.json(emptyPositions(scopeA, nextDay))) })
    await advance(20)
    expect(profit()).toHaveTextContent('0按持仓汇总')
    mounted.rerender(view(scopeB, nextDay, 3))
    expect(profit()).toHaveTextContent('未知')
  } finally {
    vi.useRealTimers()
  }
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

test('旧值短间隔重拉，恢复后继续参与当前汇总，撤权立即清空', async () => {
  let reads = 0
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/context')) return Response.json(context(scopeA))
    reads += 1
    if (reads === 1) return Response.json(overview(scopeA, day, 100, 6500))
    if (reads === 2) return Response.json(overview(scopeA, day, 200, 10_000, '2026-12-01T02:00:04Z'))
    return Response.json({}, { status: 403 })
  }))
  mount()
  expect(await screen.findByText('100')).toHaveAccessibleName('资金')
  expect(screen.getByLabelText('最新资金')).toHaveTextContent('未知')
  await waitFor(() => expect(screen.getByLabelText('最新资金')).toHaveTextContent('200'), { timeout: 2200 })
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  await waitFor(() => expect(screen.getByLabelText('资金')).toHaveTextContent('未知'))
})

test('未匹配的本次运行不会显示其他运行的交易记录', async () => {
  const { MemoryRouter } = await import('react-router-dom')
  const { default: AccountWorkspace } = await import('./AccountWorkspace')
  const current = overview(scopeA, day, 100)
  Object.assign(current.groups.order, { rows: [{ identity: { m_strInstrumentID: '510300', m_strExchangeID: 'SH',
    m_strOrderSysID: 'earlier' }, fields: {} }] })
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/attribution')) return Response.json({ status: 'partial', scope_id: scopeA, trading_day: day,
      records: [{ symbol: '510300.SH', run_id: 'old', broker_order_id: 'earlier', execution_id: null }] })
    return Response.json(current)
  }))
  const client = new QueryClient()
  clients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter><WorkspaceAccess.Provider value={{
    permissions, accountGeneration: 1, directAccount: true, account: { ...context(scopeA), status: 'ready', environment: 'simulation' },
  }}><AccountWorkspace view="trading-records" initialRunFilter="new" capability={{ available: true, reason: null }} />
  </WorkspaceAccess.Provider></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText(/暂无可核实的本次运行记录/)).toBeVisible()
  expect(screen.queryByText('earlier')).toBeNull()
  fireEvent.change(screen.getByLabelText('本次运行'), { target: { value: '' } })
  expect(await screen.findByText('earlier')).toBeVisible()
})

test('盘后跨日清算时同源部分批次保留显示，不陷入重验空白循环', async () => {
  const split = overview(scopeA, '2026-12-22', 888)
  split.status = 'partial'
  split.groups.position.trading_day = '2026-12-23'
  const fetchMock = vi.fn(async (path: string) => {
    if (path.endsWith('/context')) return Response.json(context(scopeA, '2026-12-23'))
    return Response.json(split)
  })
  vi.stubGlobal('fetch', fetchMock)
  mount()
  expect(await screen.findAllByText('888')).toHaveLength(2)
  expect(fetchMock.mock.calls.filter(([p]) => String(p).endsWith('/context'))).toHaveLength(1)
})

test.each(['overview', 'account', 'trading-records'] as const)('%s 后台读取不改变按钮和账户状态，用户刷新复用在途请求', async view => {
  const { MemoryRouter } = await import('react-router-dom')
  const { default: AccountWorkspace } = await import('./AccountWorkspace')
  let finish!: (value: Response) => void
  let reads = 0
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (!path.endsWith('/account/overview')) return Response.json({}, { status: 503 })
    if (++reads === 1) return Response.json(overview(scopeA, day, 123))
    return new Promise<Response>(resolve => { finish = resolve })
  }))
  const client = new QueryClient()
  clients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter><WorkspaceAccess.Provider value={{
    permissions, accountGeneration: 1, directAccount: true, account: { ...context(scopeA), status: 'ready', environment: 'simulation' },
  }}><AccountWorkspace view={view} capability={{ available: true, reason: null }} />
  </WorkspaceAccess.Provider></MemoryRouter></QueryClientProvider>)
  const button = await screen.findByRole('button', { name: view === 'overview' ? '刷新' : '刷新账户' })
  const status = screen.getByRole('status', { name: '账户状态' })
  const label = status.textContent
  expect(status).toHaveTextContent('最后更新 2026-12-01 10:00:00')
  expect(status.querySelector('.status-badge')).toBeNull()
  expect(screen.getAllByText(/10:00:00/)).toHaveLength(1)
  const key = ['independent-account-overview', scopeA, day, 1]
  expect(client.getQueryData<{refreshIn: number}>(key)?.refreshIn).toBeLessThanOrEqual(2700)
  let pending!: Promise<void>
  await act(async () => {
    pending = client.refetchQueries({ queryKey: key })
    await new Promise(resolve => setTimeout(resolve, 10))
  })
  expect(reads).toBe(2)
  expect(button).toBeEnabled()
  expect(status.textContent).toBe(label)
  expect(status.querySelector('.status-badge')).toBeNull()
  fireEvent.click(button)
  expect(button).toBeDisabled()
  expect(reads).toBe(2)
  await act(async () => {
    finish(Response.json(overview(scopeA, day, 456, 10000, '2026-12-01T02:00:03Z')))
    await pending
  })
  await waitFor(() => expect(button).toBeEnabled())
  await waitFor(() => expect(status).toHaveTextContent('10:00:03'))
  expect(status.querySelector('.status-badge')).toBeNull()
  expect(screen.getAllByText(/10:00:03/)).toHaveLength(1)
})

test('总览平稳展示仍有效的旧值，不用旧持仓汇总市值或旧委托判断风险', async () => {
  const { MemoryRouter } = await import('react-router-dom')
  const { default: AccountWorkspace } = await import('./AccountWorkspace')
  const current = overview(scopeA, day, 987, 6500)
  const amount = { availability: 'present', value: 700, reason: null }
  Object.assign(current.groups.position, { rows: [{ identity: {}, fields: { quantity: amount, market_value: amount } }] })
  Object.assign(current.groups.order, { rows: [{ identity: {}, fields: { working_quantity: amount } }] })
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/account/overview')) return Response.json(current)
    if (path.endsWith('/archive/status')) return Response.json({ enabled: true, status: 'partial', trading_day: day,
      missing_count: 2, first_gap_day: '2026-11-30' })
    return Response.json({}, { status: 503 })
  }))
  const client = new QueryClient()
  clients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter><WorkspaceAccess.Provider value={{
    permissions, accountGeneration: 1, directAccount: true, account: { ...context(scopeA), status: 'ready', environment: 'simulation' },
  }}><AccountWorkspace view="overview" capability={{ available: true, reason: null }} />
  </WorkspaceAccess.Provider></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByTitle('987元')).toBeVisible()
  expect(screen.queryByText(/(数据|资金)延迟/)).toBeNull()
  expect(screen.getByRole('heading', { name: '总金额（元）' }).parentElement).toHaveTextContent('987')
  expect(screen.getByRole('heading', { name: '总持仓金额（元）' }).parentElement).toHaveTextContent('未知')
  expect(screen.getByRole('heading', { name: '委托记录' }).parentElement).toHaveTextContent('1')
  expect(screen.getByText(/账户在挂数量待核实/)).toBeVisible()
  expect(screen.queryByText(/1 笔在挂/)).toBeNull()
  expect(await screen.findByText(/2026-11-30 起有 2 项/)).toBeVisible()
})

const chartProps = vi.hoisted(() => vi.fn())
vi.mock('../components/MarketCandlestickChart', () => ({
  MarketCandlestickChart: ({ fills }: { fills: unknown[] }) => {
    chartProps(fills)
    return <output aria-label="成交点">{fills.length}</output>
  },
}))

test('行情保留带时间的旧持仓和成交点，来源失联时一起清除', async () => {
  const { MemoryRouter } = await import('react-router-dom')
  const { default: MinuteWorkspace } = await import('./MinuteWorkspace')
  const current = overview(scopeA, day, 100, 6500)
  const present = (value: string | number) => ({ availability: 'present', value, reason: null })
  Object.assign(current.groups.deal, { rows: [{ identity: { m_strInstrumentID: '600000', m_strExchangeID: 'SH',
    m_strTradeID: 'abc' }, fields: { side: present(48), date: present(day), time: present('10:00:00') } }] })
  vi.stubGlobal('fetch', vi.fn(async path => {
    if (path.endsWith('/account/overview')) return Response.json(current)
    if (path.includes('/chart/')) return Response.json({ schema_version: '1.6', symbol: '600000.SH', period: '1d',
      data_available: true, candles: [{ occurred_at: '2026-12-01T00:00:00+08:00', open: 3, high: 3.1, low: 2.9, close: 3, volume: 10 }] })
    return Response.json({}, { status: 503 })
  }))
  const client = new QueryClient()
  clients.push(client)
  const view = (verified: boolean) => <QueryClientProvider client={client}><MemoryRouter><WorkspaceAccess.Provider value={{
    permissions, accountGeneration: verified ? 1 : 2, directAccount: true,
    account: verified ? { ...context(scopeA), status: 'ready', environment: 'simulation' } : undefined,
  }}><MinuteWorkspace initialSearch="600000.SH" capability={{ available: true, reason: null, periods: ['1d'] }} />
  </WorkspaceAccess.Provider></MemoryRouter></QueryClientProvider>
  const mounted = render(view(true))
  expect(await screen.findByText(/成交数据延迟 · 原观测时间/)).toBeVisible()
  expect(screen.getByLabelText('成交点')).toHaveTextContent('1')
  expect(screen.getByText('600000.SH · 证券 · 持仓')).toBeVisible()
  const markers = chartProps.mock.lastCall?.[0]
  current.observed_at = '2026-12-01T02:00:03Z'
  Object.assign(current.groups.deal, { freshness: 'fresh', valid_for_ms: 10000,
    received_at: current.observed_at, published_at: current.observed_at })
  await act(async () => { await client.refetchQueries({ queryKey: ['independent-account-overview'] }) })
  expect(await screen.findByText('买卖点来自账户已发布成交')).toBeVisible()
  expect(chartProps.mock.lastCall?.[0]).toBe(markers)
  mounted.rerender(view(false))
  expect(screen.getByLabelText('成交点')).toHaveTextContent('0')
  expect(screen.queryByText('600000.SH · 证券 · 持仓')).toBeNull()
})

test('慢查询仅扣除额外往返耗时，新到分项仍为最新，早到分项按原期限过期', async () => {
  let now = 1000
  const timer = vi.spyOn(performance, 'now').mockImplementation(() => now)
  try {
    vi.stubGlobal('fetch', vi.fn(async path => {
      if (path.endsWith('/context')) return Response.json(context(scopeA))
      const result = overview(scopeA, day, 100)
      Object.assign(result.groups.position, { freshness: 'stale', valid_for_ms: 3000 })
      Object.assign(result.groups.deal, { freshness: 'stale', valid_for_ms: 150 })
      const elapsed = now === 1000 ? 8000 : 0
      if (elapsed) now += 8200
      return Response.json({ ...result, server_elapsed_ms: elapsed })
    }))
    const client = mount()
    expect(await screen.findAllByText('100')).toHaveLength(2)
    const data = client.getQueryData<{ expires: Record<string, number>; refreshIn: number }>(
      ['independent-account-overview', scopeA, day, 1])
    expect(data?.expires.account).toBe(now + 9800)
    expect(data?.expires.position).toBe(now + 2800)
    expect(data?.expires.deal).toBeLessThan(now)
    expect(data?.refreshIn).toBe(900)
    await act(async () => { await client.refetchQueries({ queryKey: ['independent-account-overview'] }) })
    const repeated = client.getQueryData<{ expires: Record<string, number> }>(
      ['independent-account-overview', scopeA, day, 1])
    expect(repeated?.expires.account).toBe(data?.expires.account)
    expect(repeated?.expires.position).toBe(data?.expires.position)
    expect(repeated?.expires.deal).toBeLessThan(now)
  } finally {
    timer.mockRestore()
  }
})
