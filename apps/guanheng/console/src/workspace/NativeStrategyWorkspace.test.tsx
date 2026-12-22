import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import NativeStrategyWorkspace from './NativeStrategyWorkspace'
import { fetchReadJson } from '../api'
import { fetchOperations } from './operationsApi'
import { operationsFixture } from './operations.fixture'
import { WorkspaceAccess } from './workspaceAccess'

vi.mock('../api', () => ({ fetchReadJson: vi.fn() }))
vi.mock('./operationsApi', () => ({ fetchOperations: vi.fn() }))

afterEach(() => { cleanup(); vi.resetAllMocks(); vi.unstubAllGlobals() })

test.each([
  { link: '', onlineVersion: '1.0', expected: 'hft_if@1.0' },
  { link: '&strategy=dual_thrust_etf%401.0', onlineVersion: '1.0', expected: 'dual_thrust_etf@1.0' },
  { link: '', onlineVersion: '3.0', expected: 'dual_thrust_etf@1.0' },
])('总览组合链接核对在线版本 $onlineVersion 并选中 $expected', async ({ link, onlineVersion, expected }) => {
  vi.mocked(fetchOperations).mockResolvedValue({ ...operationsFixture, native_wt_monitor: {
    state: 'available', group_id: 'demo', running: true, strategies: [], channels: [],
  } })
  const definition = (strategy_id: string, strategy_version: string) => ({ strategy_id, strategy_version,
    display_name: strategy_id, description: strategy_id, historical_versions: [] })
  vi.mocked(fetchReadJson).mockImplementation(async path => {
    if (path === '/v1/ui/strategy-catalog') return { schema: 'guanheng.strategy-catalog.v1', read_only: true, scope: 'registered-definitions',
      strategies: [definition('dual_thrust_etf', '1.0'), definition('hft_if', '1.0'), definition('hft_if', '2.0')] }
    if (String(path).startsWith('/v1/ui/native-wt/monitor?')) return {
      group_id: 'other', groups: ['demo', 'other'], strategies: [], channels: [], state: 'ready', rows: [], total: 0,
    }
    return []
  })
  const fetch = vi.fn(async (path: string) => {
    if (path.endsWith('/groups')) return Response.json({ slots: ['demo', 'other'], groups: {
      other: { name: '其他组合', strategy: 'hft_if', members: [] },
    } })
    if (path.endsWith('?group_id=other')) return Response.json({ enabled: true, group_id: 'other',
      strategies: [{ id: 'hft_if', strategy_version: onlineVersion, name: 'IF', unavailable: null }],
      current_run: { group_id: 'other', state: 'stopped' } })
    return Response.json({}, { status: 404 })
  })
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  const remember = vi.fn()
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/strategies?monitor_group=other' + link]}>
    <WorkspaceAccess.Provider value={{ directAccount: false, accountGeneration: 0, preferredStrategy: 'dual_thrust_etf@1.0', setPreferredStrategy: remember }}>
      <NativeStrategyWorkspace />
    </WorkspaceAccess.Provider>
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('其他组合 · other')).toBeVisible()
  expect(screen.getByLabelText('受管组合')).toHaveValue('other')
  expect(await screen.findByLabelText('查看组合')).toHaveValue('other')
  expect(await within(screen.getByRole('region', { name: '策略组控制' })).findByText('已停止')).toBeVisible()
  await waitFor(() => expect(screen.getByLabelText('选择版本')).toHaveValue(expected))
  expect(remember).not.toHaveBeenCalledWith('hft_if@1.0')
  expect(fetch.mock.calls.map(([path]) => path).filter(path => path.startsWith('/v1/ui/strategy-control?')))
    .toEqual(['/v1/ui/strategy-control?group_id=other'])
  client.clear()
})

test('策略成交使用原版 WT 记录，未监测的进程状态不影响读取', async () => {
  vi.mocked(fetchOperations).mockResolvedValue({ ...operationsFixture, native_wt_monitor: {
    state: 'available', group_id: 'demo', running: null, strategies: ['native_cta'], channels: [],
  } })
  vi.mocked(fetchReadJson).mockResolvedValue({ trades: [
    { code: 'SSE.ETF.510300', time: 202404101330, direction: 'LONG', offset: 'OPEN', price: 4.25, volume: 100, fee: 1 },
  ] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  render(<QueryClientProvider client={client}><MemoryRouter><NativeStrategyWorkspace tradesOnly /></MemoryRouter></QueryClientProvider>)
  const table = await screen.findByRole('table')
  expect(table).toHaveTextContent('2024-04-10 13:30')
  expect(table).toHaveTextContent('SSE.ETF.510300')
  expect(screen.getByText('demo · 进程未监测')).toBeVisible()
  expect(fetchReadJson).toHaveBeenCalledWith('/v1/ui/native-wt/strategy-trades?strategy_id=native_cta', 'WT 策略成交', expect.any(AbortSignal))
  client.clear()
})

test('分账策略优先展示账本并默认折叠运行控制与引擎监控抽屉', async () => {
  vi.mocked(fetchOperations).mockResolvedValue({ ...operationsFixture,
    current_run: { group_id: 'g1', run_id: 'run-1', strategy_id: 'alloc_s', strategy_version: '1.0', state: 'running',
      observed_at: '2026-12-22T15:00:00Z',
      settings: { entry: 'run.py', instruments: ['SSE.ETF.510300'], benchmarks: [], parameters: { initial_cash: 100000 } } },
    native_wt_monitor: { state: 'available', group_id: 'g1', running: true, strategies: ['alloc_s'], channels: [] },
  })
  vi.mocked(fetchReadJson).mockImplementation(async path => {
    if (path === '/v1/ui/strategy-catalog') return { schema: 'guanheng.strategy-catalog.v1', read_only: true, scope: 'registered-definitions',
      strategies: [{ strategy_id: 'alloc_s', strategy_version: '1.0', display_name: '测试分账',
        description: '策略的运行、持仓与成交由WT发布。', historical_versions: [] }] }
    if (String(path).startsWith('/v1/ui/native-wt/monitor?')) return {
      group_id: 'g1', groups: ['g1'], strategies: ['alloc_s'], channels: [], state: 'ready', rows: [], total: 0,
    }
    return []
  })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('/groups')) return Response.json({ slots: ['g1'], groups: { g1: { name: '默认组', strategy: 'alloc_s', members: [] } } })
    if (path.includes('/strategy-control')) return Response.json({ enabled: true, group_id: 'g1',
      strategies: [{ id: 'alloc_s', strategy_version: '1.0', name: '测试分账', position_policy: 'allocation', unavailable: null }],
      current_run: { group_id: 'g1', run_id: 'run-1', strategy_id: 'alloc_s', strategy_version: '1.0', state: 'running',
        settings: { entry: 'run.py', instruments: ['SSE.ETF.510300'], benchmarks: [], parameters: { initial_cash: 100000 } } } })
    if (path.includes('/strategy-allocation')) return Response.json({
      read_only: true, available: true, live: true, trading_day: '2026-12-22', members: [],
    })
    return Response.json({}, { status: 404 })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/strategies?strategy=alloc_s%401.0']}>
    <WorkspaceAccess.Provider value={{ directAccount: false, accountGeneration: 0 }}>
      <NativeStrategyWorkspace />
    </WorkspaceAccess.Provider>
  </MemoryRouter></QueryClientProvider>)
  const panel = await screen.findByRole('region', { name: '策略分账账本' })
  const opsSummary = screen.getByText('运行控制与组合管理')
  const opsDetails = opsSummary.closest('details')!
  expect(panel.compareDocumentPosition(opsDetails) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(opsDetails).not.toHaveAttribute('open')
  expect(screen.queryByText('策略的运行、持仓与成交由WT发布。')).not.toBeInTheDocument()
  expect(screen.queryByText('本次实际参数')).not.toBeInTheDocument()
  client.clear()
})
