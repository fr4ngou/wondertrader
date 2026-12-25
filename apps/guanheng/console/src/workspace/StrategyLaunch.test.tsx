import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import StrategyLaunch, { carry, type Draft } from './StrategyLaunch'
import { WorkspaceAccess } from './workspaceAccess'
import { RunFields } from './WtRunControls'
import { PortfolioSummary } from './WtpyArchiveReport'

const runner = { id: 'sample', name: '例子', strategy_version: 'v1', engine: 'cta', instruments: ['SSE.ETF.510300'],
  parameters: { days: { label: '周期窗口', type: 'integer', default: 10 } }, start: '2024-01-09', end: '2024-01-10' }
const snapshot = { strategy: runner.id, strategy_version: 'v1', parameters: { days: 12, onlineOnly: 1 } }
function Address() {
  const navigate = useNavigate()
  return <><output aria-label="地址">{useLocation().pathname}</output>
    {[12, 20].map(days => <button key={days} onClick={() => navigate('/strategy-management', {
      state: { draft: carry({ ...snapshot, parameters: { days } }) },
    })}>报告 {days}</button>)}</>
}
function setup(mode: 'manage' | 'online' | 'backtest', draft?: Draft, search = '?launch=1', environment?: string, options = {
  denied: false, unavailable: '', blocker: '', old: false, retry: false,
}) {
  const submit = vi.fn()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const runners = [{ ...runner, unavailable: options.unavailable }, { ...runner, name: '高频', engine: 'hft', id: 'hft_if' },
    { ...runner, name: '样本', id: 'dual_thrust_etf', market_data: { mode: 'sample_csv' } },
    { ...runner, name: 'Go趋势', id: 'go_cta', runtime: 'wtgo' }]
  const permission = { enabled: !options.denied, reason: '权限受限' }
  const permissions = { strategy: permission, backtest: permission, watchlist: permission, account: permission }
  let failure = environment?.startsWith('/') ? environment : undefined
  let retry = options.retry
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    if (failure && url.endsWith(failure)) {
      failure = undefined
      return Response.json({ detail: { message: '读取失败' } }, { status: 503 })
    }
    if (url.endsWith('/groups')) return Response.json({ slots: ['manual'], groups: {
      auto: { name: '自动组', strategy: 'dual_thrust_etf', revision: 'rev', auto_created: true, members: [] },
      hft: { name: '高频组', strategy: 'hft_if', revision: 'rev', auto_created: true, members: [] },
      funded: { name: '本金组', strategy: 'sample', revision: 'rev', primary_budget: 20000, members: [{ name: 'child', parameters: { initial_cash: 50000 } }] },
      mixed: { name: '等权组', strategy: 'sample', revision: 'rev', members: [{ name: 'child', parameters: { initial_cash: 50000 } }] },
      go_group: { name: 'Go组合', strategy: 'go_cta', runtime: 'wtgo', revision: 'rev', members: [{ name: 'child', strategy: 'go_cta' }] },
      unknown_group: { name: '未知组', strategy: 'sample', runtime: 'unknown', revision: 'rev', members: [{ name: 'child', strategy: 'sample' }] },
      manual: { name: '手工组', strategy: 'sample', revision: 'rev', members: [] } } })
    if (url.endsWith('/drafts')) return Response.json(options.old ? { 'strategy:sample': { ...carry(snapshot), version: 'v0' } } : {})
    if (url.endsWith('/backtest-jobs')) return Response.json(runners)
    if (init.method === 'GET') return Response.json({ enabled: true, strategies: runners, start_blocker: options.blocker,
      current_run: { run_id: 'saved', strategy_id: runner.id, strategy_version: 'v1', settings: snapshot } })
    if (url.includes('/resolve?')) return Response.json({ differences: [] })
    if (url.endsWith('/preview')) return Response.json({ group_id: 'auto', preview_digest: 'pin', auto_create: true, deployment_digest: 'actual',
      allocation_preview: environment === 'live' ? { status: 'ready', available_cash: 500, requires_inventory: true,
        inventory_baseline: 'baseline', holdings: [{ symbol: '510300.SH', quantity: 200, sellable: 100, parts: [{ member: 'uid/sample' }] }] } : undefined,
      existing_groups: [{ group_id: 'manual', name: '手工组' }], account_environment: environment,
      execution_mode: environment === 'live' ? 'qmt_counter' : environment === 'simulation' ? 'local_paper' : 'read_only',
      strategy_version: 'v1', effective: { strategy: runner.id, parameters: snapshot.parameters } })
    submit(JSON.parse(init.body))
    if (retry) { retry = false; throw Error('超时') }
    return Response.json({})
  }))
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[{ pathname: '/', search, state: { draft } }]}>
      <WorkspaceAccess.Provider value={{ permissions, directAccount: false, accountGeneration: 0 }}>
        <StrategyLaunch mode={mode} /><Address />
      </WorkspaceAccess.Provider>
    </MemoryRouter></QueryClientProvider>)
  return Object.assign(submit, { client })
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


const defaults = { denied: false, unavailable: '', blocker: '', old: false, retry: false }

test.each([['auto', 'dual_thrust_etf'], ['hft', 'hft_if']])('在线自动组 %s 通过单策略回测', async (group, strategy) => {
  const submit = setup('backtest', carry({ ...snapshot, strategy, portfolio_id: group, group_revision: 'rev' }),
    '?launch=1&monitor_group=' + group)
  const button = await screen.findByText('提交回测任务')
  expect(screen.queryByText(/组合 \[wtpy\] · 高频组/)).toBeNull()
  expect(screen.queryByLabelText('模拟本金（元）')).toBeNull()
  fireEvent.click(button)
  await waitFor(() => expect(submit).toHaveBeenCalledOnce())
  expect(submit.mock.calls[0][0].strategy).toBe(strategy)
  expect(submit.mock.calls[0][0]).not.toHaveProperty('group_id')
  expect(submit.mock.calls[0][0]).not.toHaveProperty('group_revision')
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/strategy-control'))).toBe(false)
})

test('网址高频组转单策略，成员资金缺失时组合默认等权', async () => {
  setup('backtest', undefined, '?launch=1&monitor_group=hft')
  const target = await screen.findByLabelText('运行目标')
  await waitFor(() => expect(target).toHaveValue('strategy:hft_if'))
  fireEvent.change(target, { target: { value: 'group:mixed' } })
  expect(await screen.findByLabelText(/指定成员模拟本金比例/)).not.toBeChecked()
  expect(screen.getByLabelText('child · 模拟权重')).toHaveValue(1)
  expect(screen.getByLabelText('sample · 模拟权重')).toHaveValue(1)
})

test('旧草稿使用默认值，后台刷新保留编辑', async () => {
  const submit = setup('online', undefined, '?launch=1', undefined, { ...defaults, old: true })
  expect(await screen.findByText(/已忽略旧版本草稿/)).toBeVisible()
  const field = screen.getByLabelText('周期窗口')
  expect(field).toHaveValue(10)
  fireEvent.change(field, { target: { value: '19' } })
  submit.client.setQueryData(['strategy-drafts'], { 'strategy:sample': carry(snapshot) })
  await waitFor(() => expect(screen.queryByText(/已忽略旧版本草稿/)).toBeNull())
  expect(screen.getByLabelText('周期窗口')).toHaveValue(19)
  expect(screen.getByText('预览在线启动')).toBeEnabled()
})

test('无效组合可选首个策略恢复', async () => {
  setup('online', undefined, '?launch=1&monitor_group=deleted')
  expect(await screen.findByText(/当前目标不可用/)).toBeDisabled()
  fireEvent.change(screen.getByLabelText('运行目标'), { target: { value: 'strategy:sample' } })
  expect(await screen.findByText('预览在线启动')).toBeEnabled()
})

test('实盘确认采用预览部署与接管基线并刷新目录', async () => {
  const submit = setup('online', undefined, '?launch=1', 'live')
  const invalidate = vi.spyOn(submit.client, 'invalidateQueries')
  fireEvent.click(await screen.findByText('预览在线启动'))
  expect(await screen.findByText(/账户可用资金 500/)).toBeVisible()
  fireEvent.change(screen.getByLabelText('sample 接管股数'), { target: { value: '100' } })
  fireEvent.click(screen.getByText('确认启动在线'))
  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['strategy-groups'] }))
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({ expected_execution_mode: 'qmt_counter',
    expected_deployment_digest: 'actual', inventory_baseline: 'baseline', inventory_quantities: { 'uid/sample': { '510300.SH': 100 } } }))
})

test.each([
  ['manage', '保存草稿', { denied: true }], ['backtest', '提交回测任务', { denied: true }],
  ['online', '预览在线启动', { denied: true }], ['online', '预览在线启动', { blocker: '需要重启' }],
  ['backtest', '提交回测任务', { unavailable: '缺少数据' }],
] as const)('%s %s 拦截无权限和不可用状态', async (mode, button, flags) => {
  setup(mode, undefined, '?launch=1', undefined, { ...defaults, ...flags })
  expect(await screen.findByText(button)).toBeDisabled()
})

test('回测超时重试沿用作业编号', async () => {
  const submit = setup('backtest', undefined, '?launch=1', undefined, { ...defaults, retry: true })
  fireEvent.click(await screen.findByText('提交回测任务'))
  await screen.findByText('超时')
  fireEvent.click(screen.getByText('提交回测任务'))
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
  const jobs = vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'PUT').map(([url]) => url)
  expect(jobs).toHaveLength(2)
  expect(jobs[0]).toBe(jobs[1])
})

test('连续从两份报告进入管理页会载入各自的参数', async () => {
  setup('manage')
  await screen.findByLabelText('周期窗口')
  for (const days of [12, 20]) {
    fireEvent.click(screen.getByText('报告 ' + days))
    await waitFor(() => expect(screen.getByLabelText('周期窗口')).toHaveValue(days))
  }
})

test('草稿读取失败暂停保存，重试成功后恢复', async () => {
  setup('manage', undefined, '', '/drafts')
  expect(await screen.findByRole('alert')).toHaveTextContent('策略草稿读取失败')
  const save = await screen.findByRole('button', { name: '保存草稿' })
  expect(save).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: '重试' }))
  await waitFor(() => expect(screen.getByRole('button', { name: '保存草稿' })).toBeEnabled())
})

test('主策略在线本金与成员本金齐备时自动按比例分配', async () => {
  setup('backtest', undefined, '?launch=1&monitor_group=funded')
  expect(await screen.findByLabelText(/指定成员模拟本金比例/)).toBeChecked()
  expect(screen.getByLabelText('sample · 模拟权重')).toHaveValue(20000)
  expect(screen.getByLabelText('child · 模拟权重')).toHaveValue(50000)
})

test.each([
  ['manage', '/groups', '无法核对组合授权'],
  ['online', '/groups', '组合目录读取失败'],
  ['online', '/strategy-control', '策略控制信息读取失败'],
  ['backtest', '/backtest-jobs', '回测策略列表读取失败'],
] as const)('%s 查询 %s 失败时提供重试入口', async (mode, path, message) => {
  setup(mode, undefined, '?launch=1', path)
  expect(await screen.findByRole('alert')).toHaveTextContent(message)
  fireEvent.click(screen.getByRole('button', { name: '重试' }))
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  expect(await screen.findByLabelText('周期窗口')).toBeVisible()
})

test('运行目标与在线预览展示 wtpy/wtgo，回测排除 wtgo 组合且管理页拦截联合回测', async () => {
  render(<RunFields item={{ ...runner, parameters: { days: { label: '周期窗口', type: 'integer', default: 10 } }, runtime: 'wtgo', entry: 'ignored.py', entrypoint: 'go_cta_main', unavailable: null }} />)
  expect(screen.getByText('wtgo')).toBeVisible()
  expect(screen.getByText('注册入口')).toBeVisible()
  expect(screen.getByText('go_cta_main')).toBeVisible()
  expect(screen.queryByText('ignored.py')).toBeNull()
  cleanup()

  setup('online', carry(snapshot))
  const target = await screen.findByLabelText('运行目标')
  expect(await within(target).findByRole('option', { name: '[wtpy] 例子 · v1' })).toBeInTheDocument()
  expect(within(target).getByRole('option', { name: '[wtgo] Go趋势 · v1' })).toBeInTheDocument()
  expect(await within(target).findByRole('option', { name: '组合 [wtgo] · Go组合 · go_group' })).toBeInTheDocument()
  fireEvent.click(screen.getByText('预览在线启动'))
  expect(await screen.findByText(/\[wtpy\] sample @ v1/)).toBeVisible()

  cleanup()
  setup('backtest')
  const btTarget = await screen.findByLabelText('运行目标')
  expect(await within(btTarget).findByRole('option', { name: '组合 [wtpy] · 等权组 · mixed' })).toBeInTheDocument()
  expect(within(btTarget).queryByRole('option', { name: /Go组合/ })).toBeNull()

  cleanup()
  setup('manage', undefined, '?launch=1&monitor_group=go_group')
  expect(await screen.findByText('wtgo 策略组暂不支持联合回测，请按单策略分别回测')).toBeVisible()
  expect(screen.getByRole('button', { name: '发起回测' })).toBeDisabled()

  cleanup()
  setup('backtest', undefined, '?launch=1&monitor_group=go_group')
  expect(await screen.findByRole('alert')).toHaveTextContent('wtgo 策略组暂不支持联合回测，请按单策略分别回测')
  expect(screen.queryByText(/本机缺少对应可执行版本/)).toBeNull()
  expect(screen.queryByRole('button', { name: '提交回测任务' })).toBeNull()
  fireEvent.change(screen.getByLabelText('运行目标'), { target: { value: 'strategy:sample' } })
  expect(await screen.findByRole('button', { name: '提交回测任务' })).toBeEnabled()
})

test('运行时为 unknown 的策略组被阻止联合回测并显示提示', async () => {
  setup('backtest')
  const btTarget = await screen.findByLabelText('运行目标')
  expect(await within(btTarget).findByRole('option', { name: '组合 [wtpy] · 等权组 · mixed' })).toBeInTheDocument()
  expect(within(btTarget).queryByRole('option', { name: /未知组/ })).toBeNull()

  cleanup()
  setup('backtest', undefined, '?launch=1&monitor_group=unknown_group')
  expect(await screen.findByRole('alert')).toHaveTextContent('策略组运行时无法确认，请检查策略清单后再试')
  expect(screen.queryByRole('button', { name: '提交回测任务' })).toBeNull()

  cleanup()
  setup('manage', undefined, '?launch=1&monitor_group=unknown_group')
  expect(await screen.findByText('策略组运行时无法确认，请检查策略清单后再试')).toBeVisible()
  expect(screen.getByRole('button', { name: '发起回测' })).toBeDisabled()
})
