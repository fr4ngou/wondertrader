import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import NativeStrategyWorkspace from './NativeStrategyWorkspace'
import { fetchReadJson } from '../api'
import { fetchOperations } from './operationsApi'
import { operationsFixture } from './operations.fixture'

vi.mock('../api', () => ({ fetchReadJson: vi.fn() }))
vi.mock('./operationsApi', () => ({ fetchOperations: vi.fn() }))

afterEach(() => { cleanup(); vi.resetAllMocks() })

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
