import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import { BacktestLauncher, GroupControl } from './WtRunControls'

const hft = { strategy_id: 'hft_if', strategy_version: '1.0', display_name: 'IF 示例', description: '高频示例', historical_versions: [] }
const runner = { id: 'hft_if', strategy_version: '1.0', name: 'IF 示例', engine: 'hft', entry: 'custom_bt.py', unavailable: null,
  start: '2021-01-04', end: '2021-01-04', instruments: ['CFFEX.IF.HOT'], benchmarks: [],
  parameters: { freq: { label: '间隔', type: 'integer', default: 10 } } }
const observed_at = '2026-12-01T02:00:00Z'
const baseControl = { enabled: true, start_enabled: true, stop_enabled: true, group_id: 'new-group',
  strategies: [runner], current_run: { group_id: 'new-group', run_id: null, state: 'unregistered', observed_at } }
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
  fireEvent.click(screen.getByRole('button', { name: '预览回测参数' }))
  expect(screen.getByRole('heading', { name: '确认回测参数' })).toBeVisible()
  expect(submit).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '确认运行回测' }))
  await waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith({ strategy: 'hft_if', strategy_version: '1.0',
    start: '2021-01-04', end: '2021-01-04', instruments: ['CFFEX.IF.HOT'], benchmarks: [], parameters: { freq: 12 } }))
  expect(await screen.findByText('?run=' + 'a'.repeat(32))).toBeVisible()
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

test('取消在线预览没有启动；再次预览使用所选版本及参数，确认仅发送预览编号', async () => {
  const readPreview = vi.fn(), sent = vi.fn(), refresh = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (path.endsWith('/preview')) { readPreview(JSON.parse(options.body)); return Response.json(preview()) }
    if (options.method === 'POST') { sent(JSON.parse(options.body)); return Response.json({ action: 'start', state: 'accepted' }) }
    if (path.includes('/operations/')) return Response.json({ action: 'start', state: 'succeeded' })
    return Response.json(baseControl)
  }))
  const cache = show(<GroupControl selectedStrategy={hft} refresh={refresh} />)
  const preflight = await screen.findByRole('button', { name: '预览启动' })
  await waitFor(() => expect(preflight).toBeEnabled())
  fireEvent.change(screen.getByLabelText('间隔'), { target: { value: '12' } })
  fireEvent.click(preflight)
  expect(await screen.findByText('ab…12')).toBeVisible()
  expect(readPreview).toHaveBeenCalledWith({ group_id: 'new-group', tab_id: expect.any(String), strategy: 'hft_if', version: '1.0',
    parameters: { freq: 12 }, instruments: ['CFFEX.IF.HOT'], benchmarks: [] })
  fireEvent.click(screen.getByRole('button', { name: '取消预览' }))
  expect(sent).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '预览启动' }))
  fireEvent.click(await screen.findByRole('button', { name: '确认启动策略组' }))
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce())
  expect(sent).toHaveBeenCalledExactlyOnceWith({ action: 'start', group_id: 'new-group', operation_id: expect.any(String),
    preview_id: 'preview', tab_id: readPreview.mock.calls[0][0].tab_id })
  expect(await screen.findByText('启动 · 已核实完成')).toBeVisible()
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

test('停止提交已核实的运行编号，丢失响应后仅查询原操作', async () => {
  const writes = vi.fn(), reads = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (options.method === 'POST') { writes(JSON.parse(options.body)); throw new TypeError('lost') }
    if (path.includes('/operations/')) { reads(path); return Response.json({ action: 'stop', state: 'succeeded' }) }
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
