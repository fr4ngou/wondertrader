import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useState } from 'react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import { BacktestLauncher, GroupControl } from './WtRunControls'
import { WorkspaceAccess } from './workspaceAccess'

const hft = { strategy_id: 'hft_if', strategy_version: '1.0', display_name: 'IF 示例', description: '高频示例', historical_versions: [] }
const runner = { id: 'hft_if', strategy_version: '1.0', name: 'IF 示例', engine: 'hft', entry: 'custom_bt.py', unavailable: null,
  start: '2021-01-04', end: '2021-01-04', instruments: ['CFFEX.IF.HOT'], benchmarks: [],
  parameters: { freq: { label: '间隔', type: 'integer', default: 10 } } }
const observed_at = '2026-12-01T02:00:00Z'
const baseControl = { enabled: true, start_enabled: true, stop_enabled: true, group_id: 'new-group',
  strategies: [runner], current_run: { group_id: 'new-group', run_id: null, state: 'unregistered', observed_at } }
const group_id = baseControl.group_id
function Address() { return <output>{useLocation().search}</output> }
function show(node: React.ReactNode, path = '/') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>{node}<Address /></MemoryRouter></QueryClientProvider>)
  return client
}
afterEach(() => { cleanup(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

function preview(blockers: string[] = []) {
  return { preview_id: 'preview', group_id: 'new-group', strategy: 'hft_if', version: '1.0', configuration_version: 'build',
    expires_at: new Date(Date.now() + 60_000).toISOString(), entry: 'run.py', instruments: ['CFFEX.IF.HOT'], benchmarks: [],
    parameters: { freq: 12 }, blockers, preflight: { execution_mode: 'read_only', target: { binding_id: 'ab…12', account_environment: 'simulation' } } }
}

test('新建回测继承已选版本，确认前只预览，完成后打开回执指定的报告', async () => {
  const submit = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (path.endsWith('/backtest-jobs')) return Response.json([{ ...runner, strategy_version: '2.0' }, runner])
    if (options.method === 'PUT') { submit(JSON.parse(options.body)); return Response.json({ state: 'running' }) }
    return Response.json({ state: 'completed', run_id: 'a'.repeat(32) })
  }))
  const cache = show(<BacktestLauncher selectedStrategy={hft} />, '/?strategy=hft_if%401.0')
  fireEvent.click(screen.getByRole('button', { name: '新建回测' }))
  expect(await screen.findByText('custom_bt.py')).toBeVisible()
  fireEvent.change(screen.getByLabelText('间隔'), { target: { value: '12' } })
  fireEvent.change(screen.getByLabelText('交易标的'), { target: { value: 'CFFEX.IF.HOT，, ' } })
  fireEvent.click(screen.getByRole('button', { name: '预览回测参数' }))
  expect(screen.getByRole('heading', { name: '确认回测参数' })).toBeVisible()
  const confirmation = within(screen.getByRole('region', { name: '回测参数预览' }))
  expect(confirmation.getByText('间隔')).toBeVisible()
  expect(confirmation.queryByText('行情来源')).toBeNull()
  expect(submit).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '确认运行回测' }))
  await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({ strategy: 'hft_if', strategy_version: '1.0',
    start: '2021-01-04', end: '2021-01-04', instruments: ['CFFEX.IF.HOT'], benchmarks: [], parameters: { freq: 12 } }))
  expect(await screen.findByText('?run=' + 'a'.repeat(32))).toBeVisible()
  cache.clear()
})

test('回测预览按清单展示行情和参数，修改滑点后提交原生单位和原始参数', async () => {
  const submit = vi.fn()
  const strategy = { ...hft, strategy_id: 'dual_thrust_etf', display_name: 'ETF 示例' }
  const cta = { ...runner, id: strategy.strategy_id, engine: 'cta', market_data: { mode: 'sample_csv' }, instruments: ['SSE.ETF.510300'],
    parameters: {
      period: { label: 'K 线周期', type: 'string', default: 'm5' },
      barCnt: { label: '每次读取 K 线数', type: 'integer', default: 50 },
      days: { label: '突破计算窗口（根）', type: 'integer', default: 30 },
      isForStk: { label: '股票交易模式', type: 'boolean', default: true, editable: false },
    } }
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (path.endsWith('/backtest-jobs')) return Response.json([cta])
    if (options.method === 'PUT') submit(JSON.parse(options.body))
    return Response.json({ state: 'running' })
  }))
  const research = { strategy: 'dual_thrust_etf@1.0', report: 'old', start: runner.start, end: runner.end,
    values: { period: 'm5', barCnt: 50, days: 30, isForStk: false } }
  const cache = show(<BacktestLauncher selectedStrategy={strategy} research={research} />)
  await screen.findByLabelText('K 线周期')
  fireEvent.click(screen.getByRole('button', { name: '预览回测参数' }))
  const confirmation = screen.getByRole('region', { name: '回测参数预览' })
  for (const text of ['行情来源', '本地示例行情', '0 跳', 'K 线周期', '5 分钟', '每次读取 K 线数', '50 根', '突破计算窗口（根）', '30', '股票交易模式', '是']) {
    expect(within(confirmation).getAllByText(text)[0]).toBeVisible()
  }
  expect(confirmation).not.toHaveTextContent(/period|barCnt|days|isForStk|true|false|ticks|[{}]/)
  fireEvent.click(within(confirmation).getByText('与报告参数比较'))
  expect(within(confirmation).getByText('报告 否 → 本次 是')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: '返回修改' }))
  fireEvent.change(screen.getByLabelText('模拟滑点'), { target: { value: '3' } })
  fireEvent.change(screen.getByLabelText('滑点单位'), { target: { value: 'bps' } })
  fireEvent.click(screen.getByRole('button', { name: '预览回测参数' }))
  expect(screen.getByText('万分之 3')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: '确认运行回测' }))
  await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({ strategy: cta.id, strategy_version: '1.0',
    start: runner.start, end: runner.end, instruments: cta.instruments, benchmarks: [], slippage: { value: 3, unit: 'bps' },
    parameters: { period: 'm5', barCnt: 50, days: 30, isForStk: true } }))
  cache.clear()
})

test('取消任务前需要确认，使用地址中的任务编号并显示服务端最终结果', async () => {
  const sent = vi.fn()
  let state = 'running'
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') { sent(path); state = 'cancelled' }
    return Response.json({ state })
  }))
  const cache = show(<BacktestLauncher selectedStrategy={hft} />, '/?job=one')
  fireEvent.click(await screen.findByRole('button', { name: '取消任务' }))
  expect(sent).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '确认取消任务' }))
  expect(await screen.findByText('已取消')).toBeVisible()
  expect(sent).toHaveBeenCalledExactlyOnceWith('/v1/ui/backtest-tasks/one/cancel')
  cache.clear()
})

test('取消在线预览保留报告参数；再次预览使用编辑值，确认仅发送预览编号', async () => {
  const readPreview = vi.fn(), sent = vi.fn(), refresh = vi.fn(), clearResearch = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (path.endsWith('/preview')) { readPreview(JSON.parse(options.body)); return Response.json(preview()) }
    if (options.method === 'POST') { sent(JSON.parse(options.body)); return Response.json({ group_id, action: 'start', state: 'accepted' }) }
    if (path.includes('/operations/')) return Response.json({ group_id, action: 'start', state: 'succeeded' })
    return Response.json(baseControl)
  }))
  const cache = show(<WorkspaceAccess.Provider value={{ directAccount: false, accountGeneration: 0,
    onlineResearch: { strategy: 'hft_if@1.0', report: 'saved', start: '', end: '', values: { freq: 11 } }, setOnlineResearch: clearResearch }}>
    <GroupControl selectedStrategy={hft} refresh={refresh} />
  </WorkspaceAccess.Provider>)
  const preflight = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(preflight).toBeEnabled())
  expect(screen.getByLabelText('间隔')).toHaveValue(11)
  fireEvent.change(screen.getByLabelText('间隔'), { target: { value: '12' } })
  fireEvent.click(preflight)
  expect(await screen.findByText('ab…12')).toBeVisible()
  expect(readPreview).toHaveBeenCalledWith({ group_id: 'new-group', tab_id: expect.any(String), strategy: 'hft_if', version: '1.0',
    parameters: { freq: 12 }, instruments: ['CFFEX.IF.HOT'], benchmarks: [] })
  fireEvent.click(screen.getByRole('button', { name: '取消预览' }))
  expect(sent).not.toHaveBeenCalled()
  expect(clearResearch).not.toHaveBeenCalled()
  expect(screen.getByLabelText('间隔')).toHaveValue(12)
  fireEvent.click(screen.getByRole('button', { name: '预览启动' }))
  fireEvent.click(await screen.findByRole('button', { name: '确认启动策略组' }))
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce())
  expect(sent).toHaveBeenCalledExactlyOnceWith({ action: 'start', group_id: 'new-group', operation_id: expect.any(String),
    preview_id: 'preview', tab_id: readPreview.mock.calls[0][0].tab_id })
  expect(await screen.findByText('启动 · 已核实完成')).toBeVisible()
  expect(clearResearch).toHaveBeenCalledOnce()
  cache.clear()
})

test('预检阻断后不提交启动', async () => {
  const fetchMock = vi.fn(async (path) => path.endsWith('/preview')
    ? Response.json(preview(['执行身份已变更'])) : Response.json(baseControl))
  vi.stubGlobal('fetch', fetchMock)
  const cache = show(<GroupControl selectedStrategy={hft} refresh={() => {}} />)
  const preflight = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(preflight).toBeEnabled())
  fireEvent.click(preflight)
  expect(await screen.findByText('执行身份已变更')).toBeVisible()
  expect(screen.getByRole('button', { name: '确认启动策略组' })).toBeDisabled()
  expect(fetchMock).toHaveBeenCalledTimes(2)
  cache.clear()
})

test('组合定义变更使当前预览失效', async () => {
  vi.stubGlobal('fetch', vi.fn(async (path: string) => path.endsWith('/preview') ? Response.json(preview()) : Response.json(baseControl)))
  function Workspace() {
    const [version, setVersion] = useState(0)
    return <><button onClick={() => setVersion(1)}>模拟组合变更</button>
      <GroupControl selectedStrategy={hft} definitionVersion={version} refresh={() => {}} /></>
  }
  const cache = show(<Workspace />)
  const preflight = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(preflight).toBeEnabled())
  fireEvent.click(preflight)
  expect(await screen.findByRole('button', { name: '确认启动策略组' })).toBeEnabled()
  fireEvent.click(screen.getByRole('button', { name: '模拟组合变更' }))
  expect(screen.queryByRole('button', { name: '确认启动策略组' })).toBeNull()
  expect(screen.getByRole('button', { name: '预览启动' })).toBeEnabled()
  cache.clear()
})

test('停止提交已核实的运行编号，丢失响应后仅查询原操作', async () => {
  const writes = vi.fn(), reads = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') { writes(JSON.parse(options.body)); throw new TypeError('lost') }
    if (path.includes('/operations/')) { reads(path); return Response.json({ group_id, action: 'stop', state: 'succeeded' }) }
    return Response.json({ ...baseControl, current_run: { ...baseControl.current_run, state: 'running', run_id: 'run-1' } })
  }))
  const cache = show(<GroupControl refresh={() => {}} />)
  fireEvent.click(await screen.findByRole('button', { name: '停止策略组' }))
  fireEvent.click(screen.getByRole('button', { name: '确认停止策略组' }))
  expect(await screen.findByText('停止 · 已核实完成')).toBeVisible()
  expect(writes).toHaveBeenCalledExactlyOnceWith({ action: 'stop', group_id: 'new-group', operation_id: expect.any(String), run_id: 'run-1' })
  expect(reads).toHaveBeenCalledWith('/v1/ui/strategy-control/operations/' + writes.mock.calls[0][0].operation_id)
  cache.clear()
})

const operationKey = 'guanheng.strategy.operation'
const disabled = { enabled: false, reason: '管理器暂不可用' }
const noStart = { directAccount: false, accountGeneration: 0,
  permissions: { strategy: disabled, account: disabled, watchlist: disabled, backtest: disabled } }
const running = { ...baseControl, start_enabled: false,
  current_run: { ...baseControl.current_run, state: 'running', run_id: 'active' } }

test('其他组合的回执不显示，也不阻止当前组合预览', async () => {
  sessionStorage.setItem(`${operationKey}:${group_id}`, 'incorrect')
  sessionStorage.setItem(`${operationKey}:other`, 'correct')
  const fetchMock = vi.fn(async (path: string) => {
    if (path.endsWith('/operations/incorrect')) return Response.json({ group_id: 'other', action: 'start', state: 'running' })
    return Response.json(baseControl)
  })
  vi.stubGlobal('fetch', fetchMock)
  const cache = show(<GroupControl groupId={group_id} selectedStrategy={hft} refresh={() => {}} />)
  const start = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(start).toBeEnabled())
  expect(screen.queryByText('启动 · 执行中')).toBeNull()
  expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
    '/v1/ui/strategy-control?group_id=new-group', '/v1/ui/strategy-control/operations/incorrect',
  ])
  expect(sessionStorage.getItem(`${operationKey}:other`)).toBe('correct')
  cache.clear()
})

test.each(['unknown', 'missing', 'network', 'starting'])('停止权限独立于管理器和原操作的查询结果 %s', async scenario => {
  sessionStorage.setItem(operationKey, 'previous')
  const post = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') {
      post(JSON.parse(options.body))
      return Response.json({ group_id, action: 'stop', state: 'succeeded' })
    }
    if (path.endsWith('/operations/previous')) {
      if (scenario === 'missing') return Response.json({}, { status: 404 })
      if (scenario === 'network') throw new TypeError('offline')
      return Response.json(scenario === 'starting' ? { group_id, action: 'start', state: 'running', run_id: 'active' }
        : { group_id, action: 'stop', state: 'unknown', run_id: 'active' })
    }
    if (path.includes('/operations/')) return Response.json({ group_id, action: 'stop', state: 'succeeded' })
    return Response.json(scenario === 'starting' ? { ...running, current_run: { ...running.current_run, state: 'starting' } } : running)
  }))
  const cache = show(<WorkspaceAccess.Provider value={noStart}><GroupControl refresh={() => {}} /></WorkspaceAccess.Provider>)
  if (scenario === 'starting') expect(await screen.findByText('启动 · 执行中')).toBeVisible()
  else expect(await screen.findByRole('button', { name: '核对原操作' })).toBeVisible()
  if (scenario === 'missing' || scenario === 'unknown') expect(sessionStorage.getItem(operationKey)).toBeNull()
  fireEvent.click(await screen.findByRole('button', { name: '停止策略组' }))
  fireEvent.click(screen.getByRole('button', { name: '确认停止策略组' }))
  expect(await screen.findByText('停止 · 已核实完成')).toBeVisible()
  expect(post).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ action: 'stop', run_id: 'active' }))
  cache.clear()
})

test('停止提交 503 后原操作查无记录，保留错误并允许重新核实后再停', async () => {
  const post = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') {
      post()
      return Response.json({ detail: { message: '服务暂不可用' } }, { status: 503 })
    }
    if (path.includes('/operations/')) return Response.json({}, { status: 404 })
    return Response.json(running)
  }))
  const cache = show(<GroupControl refresh={() => {}} />)
  fireEvent.click(await screen.findByRole('button', { name: '停止策略组' }))
  fireEvent.click(screen.getByRole('button', { name: '确认停止策略组' }))
  expect(await screen.findByText(/未找到原操作/)).toBeVisible()
  expect(screen.getByText('服务暂不可用')).toBeVisible()
  expect(screen.getByRole('button', { name: '停止策略组' })).toBeEnabled()
  expect(sessionStorage.getItem(operationKey)).toBeNull()
  expect(post).toHaveBeenCalledOnce()
  cache.clear()
})

test.each([{ run_id: null }, { run_id: 'active', target_conflict: true }])('目标不明时提示 WatchDog 核对，不盲停 $run_id', async target => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...running, current_run: { ...running.current_run, ...target } })))
  const cache = show(<GroupControl refresh={() => {}} />)
  expect(await screen.findByText(/请在 WatchDog 核对/)).toBeVisible()
  expect(screen.queryByRole('button', { name: '停止策略组' })).toBeNull()
  cache.clear()
})

test('切换查看账户时丢弃预览，参数差异使用清单名称与原值', async () => {
  vi.stubGlobal('fetch', vi.fn(async path => Response.json(path.endsWith('/preview')
    ? { ...preview(), parameter_differences: { freq: { previous: 10, value: 12 } } } : baseControl)))
  const client = new QueryClient()
  const tree = (id: string) => <QueryClientProvider client={client}><MemoryRouter>
    <WorkspaceAccess.Provider value={{ directAccount: true, accountGeneration: 1, account: {
      scope_id: id, status: 'ready', label: id, trading_day: '2026-12-01', environment: 'simulation', observed_at,
    } }}><GroupControl selectedStrategy={hft} refresh={() => {}} /></WorkspaceAccess.Provider>
  </MemoryRouter></QueryClientProvider>
  const view = render(tree('账户 A'))
  fireEvent.click(await screen.findByRole('button', { name: '预览启动' }))
  fireEvent.click(await screen.findByText('参数差异'))
  expect(screen.getByText('原值 10 → 本次 12')).toBeVisible()
  expect(screen.getByText('账户 A')).toBeVisible()
  view.rerender(tree('账户 B'))
  expect(await screen.findByText(/查看账户已变化/)).toBeVisible()
  expect(screen.queryByRole('button', { name: '确认启动策略组' })).toBeNull()
  client.clear()
})

test('回测提交 503 保留服务端原因与预览，不轮询不存在的任务', async () => {
  const fetchMock = vi.fn(async (path, options) => options.method === 'PUT'
    ? Response.json({ detail: { message: '回测服务已暂停' } }, { status: 503 })
    : Response.json([runner]))
  vi.stubGlobal('fetch', fetchMock)
  const clear = vi.fn()
  const research = { strategy: 'hft_if@1.0', report: 'previous', start: runner.start, end: runner.end, values: { freq: 20 } }
  const cache = show(<BacktestLauncher selectedStrategy={hft} research={research} onClearResearch={clear} />)
  await screen.findByLabelText('间隔')
  fireEvent.click(screen.getByRole('button', { name: '预览回测参数' }))
  fireEvent.click(screen.getByRole('button', { name: '确认运行回测' }))
  expect(await screen.findByText('回测服务已暂停')).toBeVisible()
  expect(fetchMock).toHaveBeenCalledTimes(2)
  fireEvent.click(screen.getByRole('button', { name: '返回修改' }))
  fireEvent.click(screen.getByRole('button', { name: '取消新建回测' }))
  expect(clear).toHaveBeenCalledOnce()
  cache.clear()
})

test('清理超时后只有单独确认强制结束才提交原操作编号', async () => {
  sessionStorage.setItem(operationKey, 'original')
  const post = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') {
      post(JSON.parse(options.body))
      return Response.json({ group_id, action: 'stop', state: 'succeeded' })
    }
    if (path.endsWith('/operations/original')) return Response.json({
      action: 'stop', operation_id: 'original', group_id: running.group_id, run_id: 'active',
      state: 'unknown', stop_timeout: true,
    })
    return Response.json(running)
  }))
  const cache = show(<WorkspaceAccess.Provider value={noStart}><GroupControl refresh={() => {}} /></WorkspaceAccess.Provider>)
  fireEvent.click(await screen.findByRole('button', { name: '强制结束策略进程' }))
  expect(screen.getByRole('alert')).toHaveTextContent('在挂委托仍可能成交')
  expect(post).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '确认强制结束' }))
  expect(await screen.findByText('停止 · 已核实完成')).toBeVisible()
  expect(post).toHaveBeenCalledWith(expect.objectContaining({ action: 'stop', force_after: 'original', run_id: 'active' }))
  cache.clear()
})

test('从报告再跑时恢复回测标的、空基准及非默认滑点，不发起在线操作', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json([{ ...runner, engine: 'cta', benchmarks: ['000300.SH'] }])))
  const client = show(<BacktestLauncher selectedStrategy={hft} research={{
    strategy: 'hft_if@1.0', report: 'test', start: '2024-11-01', end: '2024-11-02',
    instruments: ['SSE.ETF.510300'], benchmarks: [], slippage: { value: 7, unit: 'bps' }, values: { freq: 13 },
  }} />)
  expect(await screen.findByLabelText('交易标的')).toHaveValue('SSE.ETF.510300')
  expect(screen.getByLabelText(/业绩基准/)).toHaveValue('')
  expect(screen.getByLabelText('滑点单位')).toHaveValue('bps')
  expect(screen.getByLabelText('模拟滑点')).toHaveValue(7)
  fireEvent.click(screen.getByText('预览回测参数'))
  expect(screen.getByText('万分之 7')).toBeVisible()
  expect(fetch).toHaveBeenCalledTimes(1)
  client.clear()
})

test('任务默认限于当前策略版本，切换全部后按任务所属策略定位', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json([
    { key: 'same', strategy: 'hft_if', strategy_version: '1.0', state: 'running' },
    { key: 'other', strategy: 'dual_thrust_etf', strategy_version: '2.0', state: 'completed' },
  ])))
  const ability = { enabled: true, reason: null }
  const client = show(<WorkspaceAccess.Provider value={{ directAccount: false, accountGeneration: 0,
    permissions: { strategy: ability, backtest: ability, watchlist: ability, account: ability } }}>
    <BacktestLauncher selectedStrategy={hft} />
  </WorkspaceAccess.Provider>)
  expect(await screen.findByText(/hft_if/)).toBeVisible()
  expect(screen.queryByText(/dual_thrust_etf/)).toBeNull()
  fireEvent.change(screen.getByLabelText('范围'), { target: { value: 'all' } })
  expect(screen.getByRole('link', { name: /dual_thrust_etf/ })).toHaveAttribute('href', '/backtests?job=other&strategy=dual_thrust_etf%402.0')
  client.clear()
})

test('首次接管只允许分配范围内持仓，修改后必须重新核对才能启动', async () => {
  const requests = vi.fn()
  let blocked = true
  const strategy = { ...hft, strategy_id: 'dual_thrust_etf' }
  const member = 'demo/dual_thrust_etf'
  const baseline = 'b'.repeat(64)
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (!path.endsWith('/preview')) return Response.json({ ...baseControl,
      strategies: [{ ...runner, id: strategy.strategy_id, engine: 'cta', instruments: ['SSE.ETF.510300'] }] })
    const body = JSON.parse(options.body)
    requests(body)
    const quantity = body.inventory_quantities?.[member]?.['510300.SH'] ?? 0
    if (quantity && blocked) {
      blocked = false
      return Response.json({ ...preview(['暂时无法核实持仓']), preview_id: 'blocked' })
    }
    return Response.json({ ...preview(), preview_id: String(quantity), strategy: strategy.strategy_id,
      preflight: { execution_mode: 'local_paper' }, parameters: { initial_cash: 1000 },
      allocation: { required: 1000000, available: 2000000, baseline, holdings: [
        { symbol: '510300.SH', quantity: 300, sellable: 100, remaining: 300 - quantity,
          remaining_sellable: quantity ? 0 : 100, parts: [{ member, quantity, sellable: quantity ? 100 : 0 }] },
        { symbol: '000001.SZ', quantity: 200, sellable: 200, remaining: 200, parts: [] },
      ] } })
  }))
  const cache = show(<GroupControl selectedStrategy={strategy} refresh={() => {}} />)
  const start = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(start).toBeEnabled())
  fireEvent.click(start)
  const input = await screen.findByLabelText('510300.SH dual_thrust_etf 接管数量')
  expect(screen.getByText(/范围外，全部留在账户/)).toBeVisible()
  fireEvent.change(input, { target: { value: '200' } })
  expect(screen.getByRole('button', { name: '确认启动策略组' })).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: '重新核对持仓分配' }))
  expect(await screen.findByText('暂时无法核实持仓')).toBeVisible()
  expect(screen.getByLabelText('510300.SH dual_thrust_etf 接管数量')).toHaveValue(200)
  expect(screen.getByRole('button', { name: '确认启动策略组' })).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: '重新核对持仓分配' }))
  expect(await screen.findByText('账户留存 100 · 其中可卖 0')).toBeVisible()
  expect(requests.mock.calls[1][0]).toMatchObject({ inventory_baseline: baseline,
    inventory_quantities: { [member]: { '510300.SH': 200 } } })
  expect(requests.mock.calls[2][0]).toEqual(requests.mock.calls[1][0])
  expect(screen.getByRole('button', { name: '确认启动策略组' })).toBeEnabled()
  fireEvent.change(await screen.findByLabelText('510300.SH dual_thrust_etf 接管数量'), { target: { value: '100' } })
  expect(screen.getByRole('button', { name: '确认启动策略组' })).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: '取消预览' }))
  fireEvent.click(await screen.findByRole('button', { name: '预览启动' }))
  expect(await screen.findByRole('button', { name: '确认启动策略组' })).toBeEnabled()
  cache.clear()
})
