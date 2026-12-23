import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import StrategyLaunch, { carry, type Draft } from './StrategyLaunch'
import { RunFields } from './WtRunControls'
import { PortfolioSummary } from './WtpyArchiveReport'

const runner = { id: 'sample', name: '例子', strategy_version: 'v1', engine: 'cta', instruments: ['SSE.ETF.510300'],
  parameters: { days: { label: '周期窗口', type: 'integer', default: 10 } }, start: '2024-01-09', end: '2024-01-10' }
const snapshot = { strategy: runner.id, strategy_version: 'v1', parameters: { days: 12, onlineOnly: 1 } }
function Address() { return <output aria-label="地址">{useLocation().pathname}</output> }
function setup(mode: 'manage' | 'online' | 'backtest', draft?: Draft, search = '?launch=1', environment?: string) {
  const submit = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    if (url.endsWith('/groups')) return Response.json({ slots: ['manual'], groups: { manual: { name: '手工组', strategy: 'sample', revision: 'rev', members: [] } } })
    if (url.endsWith('/drafts')) return Response.json({})
    if (url.endsWith('/backtest-jobs')) return Response.json([runner])
    if (init.method === 'GET') return Response.json({ enabled: true, strategies: [runner],
      current_run: { run_id: 'saved', strategy_id: runner.id, strategy_version: 'v1', settings: snapshot } })
    if (url.includes('/resolve?')) return Response.json({ differences: [] })
    if (url.endsWith('/preview')) return Response.json({ group_id: 'auto', preview_digest: 'pin', auto_create: true,
      existing_groups: [{ group_id: 'manual', name: '手工组' }], account_environment: environment,
      execution_mode: environment === 'live' ? 'qmt_counter' : environment === 'simulation' ? 'local_paper' : 'read_only',
      strategy_version: 'v1', effective: { strategy: runner.id, parameters: snapshot.parameters } })
    submit(JSON.parse(init.body)); return Response.json({})
  }))
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[{ pathname: '/', search, state: { draft } }]}>
      <StrategyLaunch mode={mode} /><Address />
    </MemoryRouter></QueryClientProvider>)
  return submit
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); sessionStorage.clear() })

test.each([['启动在线', '/strategies'], ['发起回测', '/backtests']])('策略管理：%s', async (label, address) => {
  setup('manage')
  fireEvent.click(await screen.findByRole('button', { name: label }))
  await waitFor(() => expect(screen.getByLabelText('地址')).toHaveTextContent(address))
})

test.each([
  ['simulation', '本地仿真（配置标记）'],
  ['live', '实盘（配置标记，券商环境未核实）'],
  [undefined, '账户环境待核验'],
])('启动预览标注账户环境依据：%s', async (environment, label) => {
  setup('online', carry(snapshot), '?launch=1', environment)
  fireEvent.click(await screen.findByText('预览在线启动'))
  expect(await screen.findByText(label!)).toBeVisible()
  if (environment === 'live') expect(screen.getByText('QMT 柜台 · 允许发送委托')).toBeVisible()
})

test('报告带入原参数，列出模式差异和已有组，确认才提交自动组', async () => {
  const submit = setup('online', carry(snapshot))
  expect(await screen.findByLabelText('周期窗口')).toHaveValue(12)
  expect(screen.getByText(/模式差异：onlineOnly/)).toBeVisible()
  fireEvent.click(screen.getByText('预览在线启动'))
  expect(await screen.findByText('改用 手工组')).toBeVisible()
  expect(submit).not.toHaveBeenCalled()
  fireEvent.click(screen.getByText('确认启动在线'))
  await waitFor(() => expect(submit).toHaveBeenCalledWith(expect.objectContaining({ preview_digest: 'pin', parameters: { days: 12 } })))
})

test('在线参数带入组合回测，独立指定模拟本金', async () => {
  const submit = setup('backtest', carry({ ...snapshot, portfolio_id: 'manual', group_revision: 'rev' }))
  fireEvent.change(await screen.findByLabelText('模拟本金（元）'), { target: { value: '3000' } })
  fireEvent.click(screen.getByLabelText(/指定成员模拟本金比例/))
  fireEvent.change(screen.getByLabelText('sample · 模拟权重'), { target: { value: '3' } })
  fireEvent.click(screen.getByText('提交回测任务'))
  await waitFor(() => expect(submit).toHaveBeenCalledWith(expect.objectContaining({ group_id: 'manual', group_revision: 'rev', initial_capital: 3000, weights: { sample: 3 }, data_source: 'wt_local', parameters: { days: 12 } })))
})

test('刷新只恢复编号匹配的在线快照', async () => {
  setup('backtest', undefined, '?launch=1&source_run=saved')
  expect(await screen.findByLabelText('周期窗口')).toHaveValue(12)
})

test('来源运行已替换时阻止静默改用默认参数', async () => {
  setup('backtest', undefined, '?launch=1&source_run=older')
  expect(await screen.findByText(/来源记录无法恢复/)).toBeVisible()
  expect(screen.queryByText('提交回测任务')).toBeNull()
})

test('改用同策略手工组时保留来源参数并要求重新预览', async () => {
  setup('online', carry(snapshot))
  fireEvent.click(await screen.findByText('预览在线启动'))
  fireEvent.click(await screen.findByText('改用 手工组'))
  expect(screen.getByLabelText('周期窗口')).toHaveValue(12)
  expect(screen.queryByText('确认启动在线')).toBeNull()
})

test('清单标明仅在线及仅回测', () => {
  render(<RunFields item={{ ...runner, unavailable: null, parameters: {
    live: { type: 'integer', default: 1, label: '仓位', modes: ['online'] },
    replay: { type: 'integer', default: 1, label: '窗口', modes: ['backtest'] },
  } }} />)
  expect(screen.getByLabelText('仓位（仅在线）')).toBeVisible()
  expect(screen.getByLabelText('窗口（仅回测）')).toBeVisible()
})

test('缺少原版本时保留提示并阻止复用', async () => {
  setup('online', { ...carry(snapshot), version: 'old' })
  await screen.findByText(/例子 · v1/)
  expect(screen.getByText(/缺少对应可执行版本/)).toBeVisible()
  expect(screen.queryByText('预览在线启动')).toBeNull()
})

test('组合报告显示成员贡献、冲突及对账', () => {
  const contribution = { pnl: 5000, fees: 1000, unexecuted_qty: 200, conflict_qty: 100 }
  render(<PortfolioSummary portfolio={{ ...contribution, initial: 100000, equity: 105000, orders: [], snapshot, max_drawdown: 0,
    members: { sample: contribution }, reconciliation: { group_total_filled_qty: 300, member_allocated_filled_qty: 300, residual: 0 } }} />)
  expect(screen.getByText(/组 300 .* 成员 300/)).toBeVisible()
  expect(screen.getByText(/sample · 净盈亏 5 元 · 手续费 1 元 · 未成交 200 · 冲突 100/)).toBeVisible()
})
