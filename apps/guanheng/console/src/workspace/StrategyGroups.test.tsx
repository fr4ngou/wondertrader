import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, test, vi } from 'vitest'
import { StrategyGroups } from './StrategyGroups'
import { request } from './WtRunControls'

afterEach(cleanup)

vi.mock('./WtRunControls', () => ({ request: vi.fn() }))

test('新建组合只保存成员与计划，不发启动请求', async () => {
  const choose = vi.fn()
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['demo'], groups: {} })
  render(<QueryClientProvider client={new QueryClient()}>
    <StrategyGroups enabled primary="demo" choose={choose} strategies={[{
      id: 'dual', name: 'Dual', instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null,
    }]} />
  </QueryClientProvider>)
  fireEvent.click(await screen.findByText('新建组合'))
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: 'A股' } })
  fireEvent.click(screen.getByText('添加策略实例'))
  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'two' } })
  fireEvent.click(screen.getByLabelText('异常重启一次'))
  fireEvent.click(screen.getByText('保存组合'))
  await waitFor(() => expect(choose).toHaveBeenCalledWith('demo', 'dual'))
  expect(http).toHaveBeenCalledWith('strategy-control/groups/demo', 'PUT',
    expect.objectContaining({ guard: true, weekdays: '0111110',
      members: [{ name: 'two', parameters: {}, instruments: ['SSE.ETF.510300'] }] }))
  expect(http.mock.calls.every(c => c[0].startsWith('strategy-control/groups'))).toBe(true)
})

test('成员分账金额单独录入，不能被 JSON 覆盖', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['paper'], groups: {} })
  render(<QueryClientProvider client={new QueryClient()}>
    <StrategyGroups enabled primary="paper" choose={vi.fn()} strategies={[{
      id: 'dual_thrust_etf', name: 'Dual', instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null,
      parameters: { initial_cash: { label: '分账', type: 'number', default: 0 } },
    }]} />
  </QueryClientProvider>)
  fireEvent.click(await screen.findByText('新建组合'))
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: '分账测试' } })
  fireEvent.click(screen.getByText('添加策略实例'))
  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'B' } })
  fireEvent.change(screen.getByLabelText('本地仿真分账初始资金（元）'), { target: { value: '123.45' } })
  fireEvent.change(screen.getByLabelText('参数覆盖（JSON）'), { target: { value: '{"initial_cash":999}' } })
  fireEvent.click(screen.getByText('保存组合'))
  await waitFor(() => expect(http).toHaveBeenCalledWith('strategy-control/groups/paper', 'PUT',
    expect.objectContaining({ members: [{ name: 'B', parameters: { initial_cash: 123.45 }, instruments: ['SSE.ETF.510300'] }] })))
})
