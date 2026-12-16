import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import WtMonitor from './WtMonitor'
import { fetchReadJson } from '../api'

vi.mock('../api', () => ({ fetchReadJson: vi.fn() }))
afterEach(() => { cleanup(); vi.resetAllMocks() })

test('只展示当前组合的指定成员，跨组合切换时不保留旧资金', async () => {
  const read = vi.mocked(fetchReadJson)
  read.mockImplementation(async path => {
    const params = new URL(String(path), 'http://localhost').searchParams
    const group = params.get('group_id') || 'alpha'
    const channel = params.get('scope') === 'channel'
    const member = channel ? params.get('member') || 'one' : ''
    return { group_id: group, groups: ['alpha', 'beta'], strategies: ['a', 'b'], channels: ['one', 'two'],
      member, state: group === 'beta' ? 'pending' : 'ready', running: false,
      rows: params.get('panel') === 'funds' ? [{ balance: member === 'two' ? 200 : 100 }] : [], total: 1 }
  })
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><MemoryRouter><WtMonitor bound="alpha" /></MemoryRouter></QueryClientProvider>)
  await screen.findByText('受管组合')
  fireEvent.click(screen.getByRole('button', { name: '交易通道' }))
  fireEvent.click(screen.getByRole('button', { name: '资金与盈亏' }))
  expect(await screen.findByText('100')).toBeVisible()
  fireEvent.change(screen.getByLabelText('交易通道名称'), { target: { value: 'two' } })
  expect(await screen.findByText('200')).toBeVisible()
  fireEvent.change(screen.getByLabelText('查看组合'), { target: { value: 'beta' } })
  expect(screen.queryByText('200')).toBeNull()
  expect(await screen.findByText(/恢复目录/ , { selector: 'p' })).toBeVisible()
  expect(screen.getByText(/仅查看/)).toBeVisible()
  expect(read.mock.calls.at(-1)?.[0]).toContain('group_id=beta&member=')
  client.clear()
})

test('组合日志与通道快照切换，通道 SSE 随视图关闭', async () => {
  const base = { group_id: 'one', groups: ['one'], strategies: ['s'], channels: ['c'],
    revision: 'a'.repeat(64), state: 'ready', running: true, rows: [], total: 0 }
  vi.mocked(fetchReadJson).mockImplementation(async url => {
    const params = new URL(String(url), 'http://localhost').searchParams
    if (params.get('panel') === 'logs') return { ...base, rows: [{ message: 'Runner ready' }] }
    return { ...base, member: params.get('scope') === 'channel' ? 'c' : '', local_channel: true }
  })
  let source!: MockSource
  class MockSource {
    close = vi.fn()
    addEventListener = vi.fn()
    onmessage?: (e: MessageEvent) => void
    constructor() { source = this }
  }
  vi.stubGlobal('EventSource', MockSource)
  const client = new QueryClient()
  try {
    render(<QueryClientProvider client={client}><MemoryRouter><WtMonitor bound="one" /></MemoryRouter></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: '运行日志' }))
    expect(await screen.findByText('Runner ready')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '交易通道' }))
    fireEvent.click(screen.getByRole('button', { name: '委托' }))
    await screen.findByText(/暂未返回委托/)
    act(() => source.onmessage?.(new MessageEvent('message', { data: JSON.stringify({ ...base, member: 'c',
      local_channel: true, rows: [{ orderid:'L199' }] }) })))
    expect(await screen.findByText('L199')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '持仓' }))
    expect(source.close).toHaveBeenCalled()
    expect(screen.queryByText('L199')).toBeNull()
  } finally { client.clear(); vi.unstubAllGlobals() }
})

test('过滤器保存必须确认目标调至零的风险', async () => {
  const filters = { revision: 'b'.repeat(64), editable: true,
    options: { strategy_filters: ['demo'], code_filters: [], executer_filters: [] },
    selected: { strategy_filters: [], code_filters: [], executer_filters: [] } }
  let rejected = true
  const http = vi.fn(async (_path: string, options: RequestInit) => {
    if (options.method !== 'PUT') return Response.json(filters)
    if (rejected) {
      rejected = false
      return new Response('<html>Temporary proxy error</html>', { status: 502 })
    }
    return Response.json({ saved: true })
  })
  vi.stubGlobal('fetch', http)
  const client = new QueryClient()
  try {
    const WtFilters = (await import('./WtFilters')).default
    render(<QueryClientProvider client={client}><WtFilters group="alpha" /></QueryClientProvider>)
    fireEvent.click(screen.getByText('CTA 交易过滤器'))
    fireEvent.click(await screen.findByLabelText('demo'))
    const save = screen.getByRole('button', { name: '保存过滤器' })
    expect(save).toBeDisabled()
    fireEvent.click(screen.getByLabelText(/已核实 alpha/))
    fireEvent.click(save)
    expect(await screen.findByRole('alert')).toHaveTextContent('保存结果未知，请重新读取过滤器后核实。')
    expect(http).toHaveBeenNthCalledWith(2, '/v1/ui/strategy-control/filters?group_id=alpha',
      expect.objectContaining({ method: 'PUT', body: expect.stringContaining('"strategy_filters":["demo"]') }))
    fireEvent.click(screen.getByRole('button', { name: '重新读取过滤器' }))
    await waitFor(() => expect(screen.getByLabelText('demo')).not.toBeChecked())
    fireEvent.click(screen.getByLabelText('demo'))
    fireEvent.click(screen.getByLabelText(/已核实 alpha/))
    fireEvent.click(screen.getByRole('button', { name: '保存过滤器' }))
    await screen.findByText(/规则已保存/)
  } finally { client.clear(); vi.unstubAllGlobals() }
})
