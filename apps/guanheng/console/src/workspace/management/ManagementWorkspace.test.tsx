import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import IndependentApp from '../IndependentApp'
import { ObserverThemeProvider } from '../ObserverTheme'
import { observerThemeKey } from '../observerAppearance'
import { setSessionProof } from '../../sessionApi'

const unit = { state: 'stopped', desired: false }
const status = {
  services: { collection: unit, observation: unit, wt_monitor: unit },
  upstreams: { business: { state: 'ready', active_trade_route: 'local_paper' }, strategy: unit, fullpush: unit },
  exit: { state: 'idle' },
}
const config = {
  version: 5, config: {
    collection: { contracts: '', archive_time: '22:00', archive_tick: false }, collection_enabled: true,
    observation: { max_workers: 3, request_timeout_sec: 20, overlap_days: 7, tasks: {} },
    strategies: {}, wt_monitor_port: 8080, allow_group_control: true, autostart_services: [], theme: 'system',
    strategy_root: 'strategies', backtest_archive_root: 'backtests',
  },
}
function mount(path: string, authorized = true, interrupted = false, range = {}, runningCollection = false) {
  if (authorized) setSessionProof('mock-csrf')
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/v1/ui/capabilities') return Response.json({ read_only: true, features: { minute_chart: { available: false } } })
    if (path === '/admin/api/status') {
      const services = runningCollection
        ? { ...status.services, collection: { state: 'ready', desired: true, pid: 123 } } : status.services
      return authorized ? Response.json({ ...status, services }) : Response.json({}, { status: 401 })
    }
    if (path === '/admin/api/config') return Response.json(config)
    if (path === '/admin/api/services/collection/stop') {
      return Response.json({ detail: '行情归档正在执行，请稍后停止采集' }, { status: 409 })
    }
    if (path === '/v1/ui/archive/status') return Response.json({
      enabled: true, status: 'unknown', trading_day: '2026-12-14', missing_count: null, in_progress: !interrupted,
      progress: { trading_day: '2026-12-14', updated_at: '2026-12-14T14:37:53Z',
        in_progress: !interrupted, interrupted, retry: false, history_only: true, total_count: 300, completed_count: 150, pending_count: 30 },
    })
    if (path === '/admin/api/collection/range') return Response.json(range)
    if (path === '/admin/api/collection/receipts') return Response.json({ receipts: [
      { day: '20261214', state: 'pending', in_progress: !interrupted, interrupted, failures: { '510300.SH/m1': 'source_incomplete' },
        completed_count: 150, total_count: 300, auto_retry_count: 2, auto_retry_limit: 3,
        retained_on_empty_count: 1, retained_on_empty: ['510300.SH/d1'] },
      { day: '20261213', state: 'pending', in_progress: false, completed_count: 299, total_count: 300,
        auto_retry_count: 3, auto_retry_limit: 3, failures: { '159915.SZ/m1': 'DATA_LOSS' } },
    ] })
    return Response.json({}, { status: 404 })
  })
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>
    <ObserverThemeProvider><IndependentApp /></ObserverThemeProvider>
  </MemoryRouter></QueryClientProvider>)
  return fetch
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  setSessionProof()
  localStorage.removeItem(observerThemeKey)
  delete document.documentElement.dataset.observerTheme
})

test('连接端口与主机同时覆盖，本机接入允许两项同时留空', async () => {
  const fetch = mount('/management?tab=gateways')
  const port = await screen.findByLabelText('Proxy 端口')
  const host = screen.getByLabelText('Proxy 实际访问名称')
  const local = screen.getByRole('button', { name: '接入本机凭据' })
  fireEvent.change(port, { target: { value: '18443' } })
  fireEvent.click(local)
  expect(await screen.findByText('请填写 Proxy 实际访问名称和有效端口（1–65535）。')).toBeVisible()
  expect(fetch.mock.calls.some(([path]) => path.endsWith('/connections/business/local'))).toBe(false)
  fireEvent.change(host, { target: { value: 'localhost' } })
  fireEvent.click(local)
  await waitFor(() => expect(fetch).toHaveBeenCalledWith('/admin/api/connections/business/local',
    expect.objectContaining({ body: JSON.stringify({ directory: '', ca_sha256: '', server: 'localhost', port: 18443 }) })))
  await waitFor(() => expect(local).toBeEnabled())
  fireEvent.change(port, { target: { value: '' } })
  fireEvent.change(host, { target: { value: '' } })
  fireEvent.click(local)
  await waitFor(() => expect(fetch).toHaveBeenCalledWith('/admin/api/connections/business/local',
    expect.objectContaining({ body: JSON.stringify({ directory: '', ca_sha256: '' }) })))
})

test('点击系统管理保留搜索、主题和导航，写入使用统一会话的防伪令牌', async () => {
  const fetch = mount('/account')
  const main = screen.getByRole('navigation', { name: '主要工作区' })
  const search = screen.getByRole('combobox', { name: '全局证券搜索' })
  const manage = within(main).getByRole('link', { name: '系统管理' })
  fireEvent.click(screen.getByRole('button', { name: '黑色' }))
  fireEvent.click(manage)
  expect(await screen.findByRole('table', { name: '基础服务' })).toBeVisible()
  expect(screen.getByText(/更新于 .*北京时间/)).toBeVisible()
  expect(screen.getByText('本地仿真')).toBeVisible()
  expect(manage).toHaveAttribute('aria-current', 'page')
  expect(screen.getByRole('navigation', { name: '主要工作区' })).toBe(main)
  expect(screen.getByRole('combobox', { name: '全局证券搜索' })).toBe(search)
  expect(screen.getByRole('button', { name: '黑色', pressed: true })).toBeVisible()
  const tabs = within(screen.getByRole('navigation', { name: '管理分组' }))
  expect(tabs.getAllByRole('link')).toHaveLength(7)
  fireEvent.click(tabs.getByText('市场观察'))
  const workers = await screen.findByLabelText('并行任务数')
  fireEvent.change(workers, { target: { value: '6' } })
  fireEvent.click(tabs.getByText('行情采集'))
  expect(screen.getByLabelText('启用采集服务')).toBeVisible()
  fireEvent.click(tabs.getByText('市场观察'))
  expect(screen.getByLabelText('并行任务数')).toHaveValue(6)
  fireEvent.click(screen.getByRole('button', { name: '保存设置' }))
  await waitFor(() => expect(fetch.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true))
  const payload = fetch.mock.calls.find(([, init]) => init?.method === 'PUT')![1]!.body
  expect(JSON.parse(String(payload))).toEqual({ version: 5, config: { ...config.config, observation: { ...config.config.observation, max_workers: 6 } } })
  for (const [, init] of fetch.mock.calls) {
    const headers = new Headers(init?.headers)
    expect(headers.get('X-Guanheng-CSRF')).toBe(init?.method === 'PUT' ? 'mock-csrf' : null)
    expect(headers.has('X-Guanheng-Session')).toBe(false)
  }
  fireEvent.click(within(main).getByRole('link', { name: '账户' }))
  await waitFor(() => expect(screen.queryByRole('navigation', { name: '管理分组' })).toBeNull())
})

test('WT 策略服务读取策略组开关，保存时只更改该权限', async () => {
  const fetch = mount('/management')
  const tabs = await screen.findByRole('navigation', { name: '管理分组' })
  fireEvent.click(within(tabs).getByText('WT 策略服务'))
  const toggle = await screen.findByRole('switch', { name: '允许观衡启停在线策略组' })
  expect(toggle).toBeChecked()
  fireEvent.click(toggle)
  fireEvent.click(screen.getByRole('button', { name: '保存设置' }))
  await waitFor(() => expect(fetch.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true))
  const payload = fetch.mock.calls.find(([, init]) => init?.method === 'PUT')![1]!.body
  expect(JSON.parse(String(payload))).toEqual({ version: 5, config: { ...config.config, allow_group_control: false } })
})

test('行情采集显示归档进度，缺项明细默认收起', async () => {
  mount('/management')
  const tabs = await screen.findByRole('navigation', { name: '管理分组' })
  fireEvent.click(within(tabs).getByText('行情采集'))
  const progress = await screen.findByRole('progressbar', { name: '已检查归档项目' })
  expect(progress).toHaveAttribute('value', '180')
  expect(progress).toHaveAttribute('max', '300')
  expect(screen.getByText('已检查 180 / 300 项 · 60%')).toBeVisible()
  expect(screen.getByText('2026-12-14 · QMT 历史补数')).toBeVisible()
  expect(screen.getByText('2026-12-14 22:37:53（北京时间）')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: '刷新回执' }))
  const current = (await screen.findByText('20261214')).closest('tr')!
  const details = within(current).getByText('1 项待补').closest('details')
  expect(details).not.toHaveAttribute('open')
  expect(details).toHaveTextContent('510300.SH/m1 QMT 数据不完整')
  const retained = within(current).getByText('QMT 返回空，保留旧数据 1 项').closest('details')
  expect(retained).not.toHaveAttribute('open')
  expect(retained).toHaveTextContent('510300.SH/d1')
  expect(within(current).getByText('150 / 300')).toBeVisible()
  expect(within(current).getByText('2 / 3')).toBeVisible()
  expect(screen.getByText('已达上限，可手工补数')).toBeVisible()
})

test('行情采集保存独立的 QMT 归档时间', async () => {
  const fetch = mount('/management?tab=collection')
  const archive = await screen.findByLabelText('QMT 正式归档时间')
  expect(screen.queryByRole('checkbox', { name: '归档 Tick' })).toBeNull()
  expect(screen.queryByLabelText('QuoteFactory 收盘处理时间')).not.toBeInTheDocument()
  expect(archive).toHaveValue('22:00')
  fireEvent.change(archive, { target: { value: '22:30' } })
  fireEvent.click(screen.getByRole('button', { name: '保存设置' }))
  await waitFor(() => expect(fetch.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true))
  const payload = fetch.mock.calls.find(([, init]) => init?.method === 'PUT')![1]!.body
  expect(JSON.parse(String(payload)).config.collection).toEqual({ ...config.config.collection, archive_time: '22:30' })
})

test('停止采集服务显示影响范围和归档阻止原因', async () => {
  // jsdom 缺少原生对话框方法，测试只需要切换打开状态。
  HTMLDialogElement.prototype.showModal ??= function () { this.open = true }
  HTMLDialogElement.prototype.close ??= function () { this.open = false }
  const fetch = mount('/management?tab=collection', true, false, {}, true)
  const stop = await screen.findByRole('button', { name: '停止采集服务' })
  expect(stop).toHaveTextContent('停止采集服务')
  fireEvent.click(stop)
  const dialog = await screen.findByRole('dialog', { name: '停止采集服务' })
  expect(within(dialog).getByText('盘中全推采集、正式归档和手工补数将停止调度。')).toBeVisible()
  fireEvent.click(within(dialog).getByRole('button', { name: '确认停止' }))
  expect(await within(dialog).findByText('行情归档正在执行，请稍后停止采集')).toBeVisible()
  expect(fetch).toHaveBeenCalledWith('/admin/api/services/collection/stop', expect.objectContaining({ method: 'POST' }))
})

test('归档中断时保留上次进度，回执不显示正在归档', async () => {
  mount('/management?tab=collection', true, true)
  expect(await screen.findByText(/归档中断 · 上次进度/)).toBeVisible()
  expect(screen.getByRole('progressbar')).toHaveAttribute('value', '180')
  fireEvent.click(screen.getByRole('button', { name: '刷新回执' }))
  expect(await screen.findByText('归档中断')).toBeVisible()
  expect(screen.queryByText('正在归档')).toBeNull()
})

test('管理请求遇到会话失效时撤下管理操作', async () => {
  const fetch = mount('/management', false)
  expect(await screen.findByText('需要管理权限')).toBeVisible()
  expect(fetch.mock.calls.some(([url]) => url === '/admin/api/config')).toBe(false)
  expect(screen.queryByText('启动基础服务')).toBeNull()
  fireEvent.click(screen.getByRole('link', { name: '账户' }))
  expect(await screen.findByRole('heading', { level: 1, name: '账户' })).toBeVisible()
})

test('会话过期后撤下管理操作，不保留上次的服务状态', async () => {
  const fetch = mount('/management')
  expect(await screen.findByRole('table', { name: '基础服务' })).toBeVisible()
  fetch.mockResolvedValueOnce(Response.json({ detail: '会话已过期' }, { status: 401 }))
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  expect(await screen.findByText('需要管理权限')).toBeVisible()
  expect(screen.queryByRole('table', { name: '基础服务' })).toBeNull()
  expect(screen.queryByRole('button', { name: '启动基础服务' })).toBeNull()
  expect(screen.getByRole('link', { name: '系统状态' })).toBeVisible()
})

test('策略监控跳转日志页只预选 WT 服务，不自动读取日志', async () => {
  const fetch = mount('/management?tab=logs&service=wt_monitor')
  expect(await screen.findByLabelText('日志服务')).toHaveValue('wt_monitor')
  expect(fetch.mock.calls.some(([path]) => path.startsWith('/admin/api/logs/'))).toBe(false)
})

test('区间补数默认只补缺失，三个周期共用日期与证券清单', async () => {
  const fetch = mount('/management?tab=collection')
  const submit = await screen.findByRole('button', { name: '开始补数' })
  fireEvent.change(screen.getByLabelText('开始交易日'), { target: { value: '2026-10-01' } })
  fireEvent.change(screen.getByLabelText('结束交易日'), { target: { value: '2026-11-30' } })
  fireEvent.change(screen.getByLabelText('证券代码'), { target: { value: '510300.sh， 000001.SZ' } })
  expect(screen.getByLabelText('覆盖已有数据')).not.toBeChecked()
  await waitFor(() => expect(submit).toBeEnabled())
  fireEvent.click(submit)
  expect(await screen.findByText('区间补数已登记。')).toBeVisible()
  const request = fetch.mock.calls.find(([url, req]) => url.endsWith('/collection/range') && req?.method === 'POST')
  expect(JSON.parse(String(request?.[1]?.body))).toEqual({
    start: 20261001, end: 20261130, periods: ['m1', 'm5', 'd1'], symbols: ['510300.SH', '000001.SZ'],
    overwrite: false, latest_manifest: false,
  })
})

test('区间补数按全部失败原因计数，明细仅展示样本', async () => {
  mount('/management?tab=collection', true, false, {
    state: 'partial', failed: 52, suspended_count: 3, no_data_count: 7, failures: ['510300.SH/d1 source_incomplete'],
    error_counts: { source_incomplete: 50, UNAVAILABLE: 2 },
    retained_on_empty_count: 1, retained_on_empty: ['20261016 510300.SH/d1'],
  })
  expect(await screen.findByText('来源数据不完整 · 50 项')).toBeVisible()
  expect(screen.getByText('UNAVAILABLE · 2 项')).toBeVisible()
  expect(screen.getByText(/停牌 3 项 · 无数据 7 项 · 待补 52 项/)).toBeVisible()
  expect(screen.getByText('QMT 返回空，保留旧数据 1 项').closest('details')).toHaveTextContent('20261016 510300.SH/d1')
})

test('未选周期时先校验不弹确认框，停止任务后立即刷新为已提交停止状态', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  let current: Record<string, unknown> = {}
  setSessionProof('mock-csrf')
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/v1/ui/capabilities') return Response.json({ read_only: true, features: { minute_chart: { available: false } } })
    if (path === '/admin/api/status') return Response.json(status)
    if (path === '/admin/api/config') return Response.json(config)
    if (path === '/v1/ui/archive/status') return Response.json({ enabled: true, status: 'complete', trading_day: '2026-12-14', missing_count: 0, in_progress: false })
    if (path === '/admin/api/collection/receipts') return Response.json({ receipts: [] })
    if (path === '/admin/api/collection/range' && (!init || init.method !== 'POST')) return Response.json(current)
    if (path === '/admin/api/collection/range/stop') {
      current = { ...current, stop_requested: true }
      return Response.json({ requested: true })
    }
    return Response.json({ ok: true })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/management?tab=collection']}>
    <ObserverThemeProvider><IndependentApp /></ObserverThemeProvider>
  </MemoryRouter></QueryClientProvider>)

  const submit = await screen.findByRole('button', { name: '开始补数' })
  fireEvent.change(screen.getByLabelText('开始交易日'), { target: { value: '2026-10-01' } })
  fireEvent.change(screen.getByLabelText('结束交易日'), { target: { value: '2026-10-10' } })
  fireEvent.change(screen.getByLabelText('证券代码'), { target: { value: '510300.SH' } })
  fireEvent.click(screen.getByLabelText('覆盖已有数据'))
  for (const label of ['1 分钟', '5 分钟', '日线']) fireEvent.click(screen.getByLabelText(label))
  await waitFor(() => expect(submit).toBeEnabled())
  fireEvent.click(submit)
  expect(confirm).not.toHaveBeenCalled()
  expect(await screen.findByText('请至少选择一个周期')).toBeVisible()

  current = { id: 'job-1', state: 'running', start: 20261001, end: 20261010, symbol_count: 1, total: 5, checked: 2, failed: 0, failures: [] }
  await client.invalidateQueries({ queryKey: ['management', 'archive-range'] })
  const stopBtn = await screen.findByRole('button', { name: '停止区间任务' })
  fireEvent.click(stopBtn)
  expect(await screen.findByText(/已提交停止请求，等待当前查询返回/)).toBeVisible()
  expect(screen.getByRole('button', { name: '停止区间任务' })).toBeDisabled()
  confirm.mockRestore()
  client.clear()
})
