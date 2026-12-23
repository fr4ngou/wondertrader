import { afterEach, expect, test, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Link, MemoryRouter, useLocation, useNavigate } from 'react-router-dom'
import IndependentApp from './IndependentApp'
import accountFixture from './account-v2.fixture.json'
import { accountContextKey } from './workspaceAccess'

const personalClients: QueryClient[] = []
afterEach(() => { cleanup(); personalClients.splice(0).forEach(client => client.clear()); vi.unstubAllGlobals() })

function Location() { return <output aria-label="当前路径">{useLocation().pathname}</output> }

test('连接信息首次失败仍可从账户页主动读取，元数据失败只影响自身提示', async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL) => String(input) === '/v1/ui/account/overview'
    ? Response.json(accountFixture) : new Response('', { status: 503 }))
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); personalClients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/account']}><IndependentApp /></MemoryRouter></QueryClientProvider>)
  await screen.findByRole('heading', { name: '连接信息暂时无法更新' })
  expect(await screen.findByRole('heading', { level: 1, name: '账户' })).toBeVisible()
  expect(fetch.mock.calls.filter(call => String(call[0]) === '/v1/ui/account/overview')).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: '刷新账户' }))
  expect(await screen.findByText('700')).toBeVisible()
})

test('连接信息后台失败保留账户路由和成功数据，重读连接信息后恢复', async () => {
  let failure = false
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === '/v1/ui/account/overview') return Response.json(accountFixture)
    if (String(input) === '/v1/ui/capabilities') return failure ? new Response('', { status: 503 }) : Response.json({ read_only: true,
      features: { minute_chart: { available: false, reason: null }, account: { available: false, reason: '连接信息提示关闭' } } })
    throw new Error('unexpected source')
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); personalClients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/account']}><IndependentApp /></MemoryRouter></QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button', { name: '刷新账户' }))
  await screen.findByText('700')
  failure = true
  await act(async () => { await client.refetchQueries({ queryKey: ['independent-capabilities'] }) })
  await screen.findByRole('heading', { name: '连接信息暂时无法更新' })
  expect(screen.getByRole('heading', { level: 1, name: '账户' })).toBeVisible()
  expect(screen.getByText('700')).toBeVisible()
  failure = false
  fireEvent.click(screen.getByRole('button', { name: '重新读取连接信息' }))
  await waitFor(() => expect(screen.queryByRole('heading', { name: '连接信息暂时无法更新' })).not.toBeInTheDocument())
  expect(screen.getByText('700')).toBeVisible()
})

test('交易记录路由复用只读账户能力，返回账户恢复默认持仓视图', async () => {
  const fetchMock = vi.fn(async () => Response.json({ read_only: true, features: {
    minute_chart: { available: false, reason: '行情未配置' }, account: { available: false, reason: '来源未配置' },
  } }))
  vi.stubGlobal('fetch', fetchMock)
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/orders']}><IndependentApp /><Location /></MemoryRouter>
  </QueryClientProvider>)
  expect(await screen.findByRole('heading', { level: 1, name: '交易记录' })).toBeInTheDocument()
  expect(await screen.findByText('来源未配置')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  expect(await screen.findByRole('heading', { level: 1, name: '账户' })).toBeInTheDocument()
  expect(fetchMock).toHaveBeenCalledTimes(1)
})

test('查看账户暂不可用时保留交易筛选，换账户后返回时清除旧筛选', async () => {
  const allowed = { enabled: true, reason: null }
  let context = { scope_id: 'original' as string | null, trading_day: '2026-12-14', label: '测试账户',
    environment: 'simulation', observed_at: '2026-12-14T02:00:00Z', status: 'ready' }
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === '/v1/ui/capabilities') return Response.json({ read_only: true,
      features: { minute_chart: { available: false }, account: { available: true } },
      permissions: { account: { ...allowed, direct: true }, strategy: allowed, backtest: allowed, watchlist: allowed } })
    if (String(input) === '/v1/ui/account/context') return Response.json(context)
    return Response.json({}, { status: 503 })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); personalClients.push(client)
  function Navigation() {
    const navigate = useNavigate()
    const location = useLocation()
    return <><button onClick={() => navigate(-1)}>浏览器后退</button><Link to="/orders?status=rejected">新拒单入口</Link>
      <output aria-label="交易筛选地址">{location.search}</output></>
  }
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/orders?status=working&run=old&symbol=510300.SH&type=deal']}>
    <IndependentApp /><Navigation />
  </MemoryRouter></QueryClientProvider>)
  await waitFor(() => expect(client.getQueryData(accountContextKey)).toMatchObject({ scope_id: 'original' }))
  const current = context
  context = { ...context, scope_id: null, status: 'unavailable' }
  await act(async () => { await client.refetchQueries({ queryKey: accountContextKey }) })
  context = current
  await act(async () => { await client.refetchQueries({ queryKey: accountContextKey }) })
  expect(screen.getByLabelText('交易筛选地址')).toHaveTextContent('?status=working&run=old&symbol=510300.SH&type=deal')
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  await screen.findByRole('heading', { name: '账户', level: 1 })
  context = { ...context, scope_id: 'replacement' }
  await act(async () => { await client.refetchQueries({ queryKey: accountContextKey }) })
  fireEvent.click(screen.getByRole('button', { name: '浏览器后退' }))
  await waitFor(() => expect(screen.getByLabelText('交易筛选地址')).toHaveTextContent(/^\?type=deal$/))
  fireEvent.click(screen.getByRole('link', { name: '新拒单入口' }))
  expect(screen.getByLabelText('交易筛选地址')).toHaveTextContent('?status=rejected')
})

test.each([['/research', '/market', '行情'], ['/research/legacy?tab=news', '/market', '行情'], ['/news', '/market', '行情'], ['/news/legacy', '/market', '行情'], ['/grafana/legacy', '/operations', '系统状态']])(
  'retires %s while preserving core navigation', async (initial, target, heading) => {
    const requests: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input); requests.push(url)
      if (url === '/v1/ui/capabilities') return Response.json({ read_only: true, features: {
        minute_chart: { available: false, reason: '行情来源未配置' },
      } })
      throw new Error('unexpected service request')
    }))
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[initial]}><IndependentApp /><Location /></MemoryRouter>
    </QueryClientProvider>)
    // 首次懒加载会延后Routes提交；先等待用户可见页面，再核最终导航与请求。
    expect(await screen.findByRole('heading', { name: heading, level: 1 }, { timeout: 5000 })).toBeInTheDocument()
    expect(screen.getByLabelText('当前路径')).toHaveTextContent(target)
    const nav = screen.getByRole('navigation', { name: '主要工作区' })
    expect([...nav.querySelectorAll('a')].map(a => a.textContent)).toEqual(['总览', '行情', '市场观察', '策略管理', '在线运行', '回测', '账户', '交易记录', '系统状态', '系统管理'])
    expect(nav.querySelector('a[href="/research"]')).toBeNull()
    expect(document.querySelector('iframe')).toBeNull()
    await waitFor(() => expect(requests).toEqual(target === '/operations'
      ? ['/v1/ui/capabilities', '/v1/ui/wt-instances', '/v1/ui/operations/status'] : ['/v1/ui/capabilities']))
  },
)

const personalCapability = { available: true, editable: true, max_items: 100,
  scope: 'personal-observation', affects_strategy: false, reason: null }
function personalSnapshot(symbols: string[] = [], version = 1) {
  return { schema_version: 'guanheng.personal-watchlist.v1', watchlist_id: '12345678-1234-4234-8234-123456789abc',
    version, symbols, updated_at: '2026-10-23T01:0' + (version - 1) + ':00Z',
    affects_strategy: false, editable: true, reason: null }
}
function mountPersonalMarket() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  personalClients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/market']}><IndependentApp /></MemoryRouter></QueryClientProvider>)
}

// 选择证券时工作区还会读取名称和图表；模拟行情来源不可用，以验证自选独立工作。
function mockPersonalService(handler: (url: string, init?: RequestInit) => Promise<Response>) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if ((init?.method ?? 'GET') === 'GET' && (url.startsWith('/v1/ui/securities/search?')
      || url.startsWith('/v1/ui/market/chart/'))) return new Response('', { status: 503 })
    return handler(url, init)
  }))
}

async function selectMarketSymbol(symbol: string) {
  fireEvent.change(screen.getByRole('combobox', { name: '全局证券搜索' }), { target: { value: symbol } })
  fireEvent.submit(screen.getByRole('search', { name: '证券搜索' }))
  await screen.findByRole('heading', { level: 1, name: symbol })
}

function star() { return screen.getByRole('button', { name: /^(已加入自选|加入自选)$/ }) }

function expectSymbols(symbols: string[]) {
  const watchlist = screen.getByRole('complementary', { name: '我的自选' })
  expect(within(watchlist).queryAllByRole('button', { name: /^查看 / }).map(row => row.getAttribute('aria-label')))
    .toEqual(symbols.map(symbol => `查看 ${symbol}`))
}

async function saveSymbol(symbol: string) {
  await selectMarketSymbol(symbol)
  await waitFor(() => expect(star()).toBeEnabled())
  fireEvent.click(star())
}

test('真实独立壳将个人观察能力传入行情页；分钟关闭仍可一次保存且不读旧bootstrap', async () => {
  const requests: { url: string; method: string }[] = []
  mockPersonalService(async (url, init) => {
    const method = init?.method ?? 'GET'
    requests.push({ url, method })
    if (url === '/v1/ui/capabilities') return Response.json({ read_only: true, features: {
      minute_chart: { available: false, reason: '分钟未配置' }, personal_watchlist: personalCapability,
    } })
    if (url === '/v1/ui/watchlists/default') {
      if (method === 'GET') return Response.json(personalSnapshot())
      const body = JSON.parse(String(init?.body))
      expect(body).toEqual({ schema_version: 'guanheng.personal-watchlist.v1',
        watchlist_id: '12345678-1234-4234-8234-123456789abc', expected_version: 1, symbols: ['600000.SH'] })
      return Response.json({ schema_version: 'guanheng.personal-watchlist.v1', changed: true,
        watchlist: personalSnapshot(['600000.SH'], 2) })
    }
    throw new Error('unexpected old service')
  })
  mountPersonalMarket()
  expect(await screen.findByRole('complementary', { name: '我的自选' })).toBeVisible()
  await saveSymbol('600000.SH')
  await waitFor(() => expectSymbols(['600000.SH']))
  expect(screen.getByText('只读')).toBeVisible()
  expect(star()).toHaveAttribute('aria-pressed', 'true')
  expect(requests).toEqual([{ url: '/v1/ui/capabilities', method: 'GET' },
    { url: '/v1/ui/watchlists/default', method: 'GET' }, { url: '/v1/ui/watchlists/default', method: 'PUT' }])
})

test('独立壳关闭个人观察时仍可选证券，星标禁用且零自选请求', async () => {
  const requests: string[] = []
  mockPersonalService(async url => {
    requests.push(url)
    if (url !== '/v1/ui/capabilities') throw new Error('unexpected source')
    return Response.json({ read_only: true, features: {
      minute_chart: { available: false, reason: '分钟未配置' },
      personal_watchlist: { ...personalCapability, available: false, editable: false, reason: '未配置' },
    } })
  })
  mountPersonalMarket()
  await screen.findByText('观衡连接正常')
  await selectMarketSymbol('600000.SH')
  expect(screen.getByText('手工自选暂不可用')).toBeVisible()
  expect(star()).toBeDisabled()
  expect(requests).toEqual(['/v1/ui/capabilities'])
})

type RouteReadOutcome = 'committed' | 'uncommitted' | 'different-target' | 'different-id' | 'different-order' | 'get-failure'
const routeOutcomes: RouteReadOutcome[] = ['committed', 'uncommitted', 'different-target', 'different-id', 'different-order', 'get-failure']
const routeStates = (['pending', 'unknown'] as const).flatMap(phase => routeOutcomes.map(outcome => ({ phase, outcome })))

test.each(routeStates)('跨实际路由保留$phase的完整目标；返回GET=$outcome只核实且零重发', async ({ phase, outcome }) => {
  const response = personalDeferred<Response>()
  const requests: { url: string; method: string; body?: string }[] = []
  let reads = 0
  let repaired = false
  const target = ['600000.SH', '510300.SH']
  mockPersonalService(async (url, init) => {
    const method = init?.method ?? 'GET'
    requests.push({ url, method, body: typeof init?.body === 'string' ? init.body : undefined })
    if (url === '/v1/ui/capabilities') return Response.json({ read_only: true, features: {
      minute_chart: { available: false, reason: '分钟未配置' }, account: { available: false, reason: '账户未配置' },
      personal_watchlist: personalCapability,
    } })
    if (url !== '/v1/ui/watchlists/default') throw new Error('unexpected service')
    if (method === 'PUT') return response.promise
    reads += 1
    if (reads === 1 || outcome === 'uncommitted' && !repaired) return Response.json(personalSnapshot(['600000.SH']))
    if (outcome === 'get-failure' && !repaired) throw new Error('private://secret/path')
    if (outcome === 'different-target' && !repaired) return Response.json(personalSnapshot(['000001.SZ'], 2))
    if (outcome === 'different-id' && !repaired) return Response.json({ ...personalSnapshot(target, 2),
      watchlist_id: '12345678-1234-4234-9234-123456789abc' })
    if (outcome === 'different-order' && !repaired) return Response.json(personalSnapshot([...target].reverse(), 2))
    return Response.json(personalSnapshot(target, 2))
  })
  mountPersonalMarket()
  await saveSymbol('510300.SH')
  await waitFor(() => expect(requests.filter(item => item.method === 'PUT')).toHaveLength(1))
  if (phase === 'unknown') {
    await act(async () => { response.reject(new Error('private://secret/path')) })
    await screen.findByText('保存结果待确认，请刷新自选。')
  }
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  await screen.findByRole('heading', { level: 1, name: '账户' })
  if (phase === 'pending') await act(async () => { response.reject(new Error('private://secret/path')) })
  fireEvent.click(screen.getByRole('link', { name: '行情' }))
  await waitFor(() => expect(reads).toBe(2))
  await selectMarketSymbol('510300.SH')
  if (outcome === 'committed') {
    await waitFor(() => expect(star()).toBeEnabled())
    expectSymbols(target)
    expect(star()).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('button', { name: '确认当前列表' })).not.toBeInTheDocument()
  } else {
    await screen.findByText(outcome === 'get-failure' ? '自选读取失败' : '请确认当前自选列表')
    expect(star()).toBeDisabled()
    const observed = outcome === 'different-id' ? target : outcome === 'different-order' ? [...target].reverse()
      : outcome === 'different-target' ? ['000001.SZ'] : ['600000.SH']
    expectSymbols(observed)
    if (outcome === 'get-failure') {
      expect(screen.queryByRole('button', { name: '确认当前列表' })).not.toBeInTheDocument()
      repaired = true
      fireEvent.click(screen.getByRole('button', { name: '刷新自选' }))
      await waitFor(() => expectSymbols(target))
      await waitFor(() => expect(star()).toBeEnabled())
    } else {
      fireEvent.click(screen.getByRole('button', { name: '确认当前列表' }))
      await waitFor(() => expect(star()).toBeEnabled())
    }
  }
  const puts = requests.filter(item => item.method === 'PUT')
  expect(puts).toHaveLength(1)
  expect(JSON.parse(puts[0].body!)).toEqual({ schema_version: 'guanheng.personal-watchlist.v1',
    watchlist_id: '12345678-1234-4234-8234-123456789abc', expected_version: 1, symbols: target })
  expect(screen.queryByText(/private:\/\/secret/)).not.toBeInTheDocument()
  expect(requests.every(item => ['/v1/ui/capabilities', '/v1/ui/watchlists/default'].includes(item.url))).toBe(true)
})

function personalDeferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

test('返回行情时原PUT仍在途，旧GET不解除门禁；晚异常后只GET核实', async () => {
  const response = personalDeferred<Response>()
  const methods: string[] = []
  let committed = false
  mockPersonalService(async (url, init) => {
    if (url === '/v1/ui/capabilities') return Response.json({ read_only: true, features: {
      minute_chart: { available: false, reason: '分钟未配置' }, account: { available: false, reason: '账户未配置' },
      personal_watchlist: personalCapability,
    } })
    if (url !== '/v1/ui/watchlists/default') throw new Error('unexpected service')
    methods.push(init?.method ?? 'GET')
    if (init?.method === 'PUT') return response.promise
    return Response.json(committed ? personalSnapshot(['600000.SH'], 2) : personalSnapshot())
  })
  mountPersonalMarket()
  await saveSymbol('600000.SH')
  await waitFor(() => expect(methods.filter(item => item === 'PUT')).toHaveLength(1))
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  await screen.findByRole('heading', { level: 1, name: '账户' })
  fireEvent.click(screen.getByRole('link', { name: '行情' }))
  await waitFor(() => expect(methods.filter(item => item === 'GET')).toHaveLength(2))
  await selectMarketSymbol('600000.SH')
  expect(screen.getByText('正在保存…')).toBeVisible()
  expect(star()).toBeDisabled()
  expect(screen.getByRole('button', { name: '刷新自选' })).toBeDisabled()
  await act(async () => { response.reject(new Error('response lost')) })
  await screen.findByText('保存结果待确认，请刷新自选。')
  expect(star()).toBeDisabled()
  committed = true
  fireEvent.click(screen.getByRole('button', { name: '刷新自选' }))
  await waitFor(() => expectSymbols(['600000.SH']))
  await waitFor(() => expect(star()).toBeEnabled())
  expect(methods).toEqual(['GET', 'PUT', 'GET', 'GET'])
})

test('原PUT卸载期间成功由同一owner采用，回到行情显示已保存且不重发', async () => {
  const response = personalDeferred<Response>()
  const methods: string[] = []
  let committed = false
  mockPersonalService(async (url, init) => {
    if (url === '/v1/ui/capabilities') return Response.json({ read_only: true, features: {
      minute_chart: { available: false, reason: '分钟未配置' }, account: { available: false, reason: '账户未配置' },
      personal_watchlist: personalCapability,
    } })
    if (url !== '/v1/ui/watchlists/default') throw new Error('unexpected service')
    methods.push(init?.method ?? 'GET')
    if (init?.method === 'PUT') return response.promise
    return Response.json(committed ? personalSnapshot(['600000.SH'], 2) : personalSnapshot())
  })
  mountPersonalMarket()
  await saveSymbol('600000.SH')
  await waitFor(() => expect(methods.filter(item => item === 'PUT')).toHaveLength(1))
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  await screen.findByRole('heading', { level: 1, name: '账户' })
  committed = true
  await act(async () => { response.resolve(Response.json({ schema_version: 'guanheng.personal-watchlist.v1',
    changed: true, watchlist: personalSnapshot(['600000.SH'], 2) })) })
  fireEvent.click(screen.getByRole('link', { name: '行情' }))
  await waitFor(() => expectSymbols(['600000.SH']))
  await waitFor(() => expect(star()).toBeEnabled())
  expect(methods).toEqual(['GET', 'PUT', 'GET'])
})
