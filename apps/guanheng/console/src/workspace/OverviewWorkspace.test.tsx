import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import IndependentApp from './IndependentApp'
import fixture from './account-v2.fixture.json'
import { operationsFixture } from './operations.fixture'
import comparison from './backtest-performance.fixture.json'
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

test('独立部署只展示可读取的通道与工作区链接', async () => {
  const disabled = { enabled: false, reason: '未配置' }
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    switch (String(input)) {
      case '/v1/ui/capabilities': return Response.json({ ...capabilities(false), permissions: {
        account: disabled, strategy: { ...disabled, managed: false }, watchlist: disabled, backtest: disabled,
      } })
      case '/v1/ui/operations/status': return Response.json({ ...operationsFixture, deployment: null,
        native_wt_monitor: { state: 'available', group_id: 'main', running: true, strategies: [], channels: [] } })
      case '/v1/ui/strategy-catalog': return Response.json(emptyCatalog)
      default: return Response.json({}, { status: 404 })
    }
  }))
  mount()
  const systems = within(await screen.findByRole('region', { name: '系统与通道' }))
  expect(await systems.findByRole('link', { name: 'WtMonSvr' })).toHaveAttribute('href', '/strategies')
  expect(systems.getByRole('link', { name: '行情查询' })).toHaveAttribute('href', '/market')
  expect(systems.queryByText(/QMT Proxy|Guanheng Server|市场观察采集/)).toBeNull()
  expect(systems.getAllByRole('link').every(link => !link.getAttribute('href')?.startsWith('/management'))).toBe(true)
  expect(screen.getByRole('link', { name: /查看归档状态/ })).toHaveAttribute('href', '/operations')
})

test('总览汇总策略组、通道、行情归档、市场观察和回测并提供只读详情入口', async () => {
  const at = '2026-12-14T14:31:00Z'
  const granted = { enabled: true, reason: null }
  const capability = capabilities(false)
  const report = comparison.left_entry
  const responses: Record<string, unknown> = {
    '/v1/ui/capabilities': { ...capability, features: { ...capability.features,
      market_observation: { available: true, reason: null } },
      permissions: { account: { enabled: false, reason: '尚未连接' }, strategy: { ...granted, managed: true },
        watchlist: granted, backtest: granted } },
    '/v1/ui/operations/status': {
      ...operationsFixture, current_run: { group_id: 'main', state: 'running', observed_at: at, strategy_id: 'etf',
        execution_mode: 'local_paper', report: { market: 'received', trade_channel: 'reduce_only',
          trade_channel_reason: 'cash_mismatch' } },
      native_wt_monitor: { state: 'available', group_id: 'main', running: true, strategies: ['etf'], channels: ['paper'],
        portfolios: [{ id: 'main', name: '仿真组合', running: true }, { id: 'other', name: '其他组合', running: null }] },
      deployment: { services: { web: { state: 'ready' }, collection: { state: 'idle' } },
        gateways: { business: { state: 'ready' }, fullpush: { state: 'unreachable' }, strategy: { state: 'unconfigured' } },
        gateway_observed_at: at },
    },
    '/v1/ui/archive/status': { enabled: true, status: 'unknown', trading_day: '2026-12-14',
      in_progress: true, missing_count: null, progress: { trading_day: '2026-12-14', in_progress: true,
        retry: false, history_only: true, total_count: 40, completed_count: 12, pending_count: 4, updated_at: at } },
    '/v1/ui/market-observation/updates': { scheduler: { enabled: true, state: 'running' },
      runs: [{ status: 'partial', execution_mode: 'scheduled', completed_at: at }] },
    '/v1/ui/backtest-tasks': [{ key: 'job-1', state: 'running', strategy: 'cta', accepted_at: at }],
    '/v1/ui/backtest/archive-summaries': { schema: 'nbw-archive-summary-index-v1', invalid_receipts: 0, unarchived_runs: 0,
      scope: report.scope, runs: [{ ...report, summary: { initial_capital_cny: '1000000', strategy: { id: 'etf', version: 'v1' } } }] },
  }
  const fetchMock = vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    expect(options?.method ?? 'GET').toBe('GET')
    expect(Object.hasOwn(responses, String(input))).toBe(true)
    return Response.json(responses[String(input)])
  })
  vi.stubGlobal('fetch', fetchMock)
  mount()
  const strategies = within(await screen.findByRole('region', { name: '在线策略' }))
  expect(await strategies.findByText(/本地仿真执行/)).toBeVisible()
  expect(strategies.getByText(/只减仓 · 账户可用资金与分账不符/)).toBeVisible()
  expect(strategies.getByText('交易通道 paper')).toBeVisible()
  expect(strategies.getByRole('link', { name: /其他组合\s*待核实/ })).toHaveAttribute('href', '/strategies?monitor_group=other')
  const attention = within(screen.getByRole('region', { name: '待处理事项' }))
  expect(attention.getByRole('link', { name: '全推 QMT Proxy · 连接不可用' })).toHaveAttribute('href', '/management?tab=gateways')
  const systems = within(screen.getByRole('region', { name: '系统与通道' }))
  expect(systems.getByText('等待交易时段')).toBeVisible()
  expect(await screen.findByRole('progressbar', { name: '已检查归档项目' })).toHaveAttribute('value', '16')
  expect(await screen.findByText(/部分来源待补/)).toBeVisible()
  const tasks = within(screen.getByRole('region', { name: '回测任务' }))
  expect(await tasks.findByText('1 项进行中')).toBeVisible()
  expect(tasks.getByRole('link', { name: /cta.*运行中/ })).toHaveAttribute('href', '/backtests?job=job-1')
  expect(await tasks.findByRole('link', { name: /最近归档报告/ })).toHaveAttribute('href', '/backtests?run=' + report.run_id)
  expect(fetchMock.mock.calls.every(([, options]) => (options?.method ?? 'GET') === 'GET')).toBe(true)
})
