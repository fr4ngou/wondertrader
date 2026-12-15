import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test, vi } from 'vitest'
import { StrategyGroups } from './StrategyGroups'
import { request } from './WtRunControls'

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
