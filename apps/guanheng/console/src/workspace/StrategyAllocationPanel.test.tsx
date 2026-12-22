import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import StrategyAllocationPanel, { type StrategyAllocationPayload } from './StrategyAllocationPanel'

const clients: QueryClient[] = []
afterEach(() => {
  cleanup()
  clients.splice(0).forEach(client => client.clear())
  vi.unstubAllGlobals()
})

const payload = (): StrategyAllocationPayload => ({
  read_only: true,
  available: true,
  live: true,
  trading_day: '2026-12-22',
  opening_day: '2026-12-21',
  quotes_available: true,
  selected_member: 'guanheng/manual',
  security_names: { '159780.SZ': '科创创业ETF', '510300.SH': '沪深300ETF' },
  members: [
    {
      id: 'guanheng/manual',
      security_names: { '159780.SZ': '科创创业ETF', '510300.SH': '沪深300ETF' },
      summary: {
        initial_cny: '1000000.00',
        opening_value_cny: '100000.00',
        baseline_equity_cny: '1100000.00',
        cash_cny: '999920.39',
        frozen_cash_cny: '0.00',
        available_cash_cny: '999920.39',
        total_cost_cny: '100079.61',
        market_value_cny: '102000.00',
        equity_cny: '1101920.39',
        pnl_cny: '1920.39',
        pnl_pct: '0.17',
        unrealized_cny: '1920.39',
        realized_cny: '0.00',
        fees_paid_cny: '5.01',
        marks_complete: true,
        curve_replayed: true,
      },
      positions: [
        {
          symbol: '159780.SZ',
          name: '科创创业ETF',
          quantity: 1000,
          yesterday_quantity: 900,
          sellable_quantity: 900,
          frozen_quantity: 100,
          onroad_buy_quantity: 0,
          total_cost_cny: '751.01',
          cost_price_cny: '0.7510',
          exact_cost_price_cny: '0.751010',
          last_price_cny: '0.76',
          price_source: 'snapshot',
          price_observed_at: '2026-12-22T07:00:00Z',
          market_value_cny: '760.00',
          float_profit_cny: '8.99',
          float_profit_pct: '1.20',
          opened_at: null,
        },
      ],
      orders: [
        {
          command: 'cmd-1',
          decision: 'dec-1',
          symbol: '159780.SZ',
          name: '科创创业ETF',
          day: '2026-12-21',
          side: 'buy',
          price_cny: '0.746',
          quantity: 100,
          filled: 100,
          remaining: 0,
          state: 'filled',
          broker_order_id: 'B-1',
          accepted_at: null,
          closed: true,
          cancel_requested: false,
        },
        {
          command: 'cmd-2',
          decision: 'dec-2',
          symbol: '510300.SH',
          name: '沪深300ETF',
          day: '2026-12-22',
          side: 'sell',
          price_cny: '4.1',
          quantity: 100,
          filled: 0,
          remaining: 100,
          state: 'pending',
          broker_order_id: 'B-2',
          accepted_at: null,
          closed: false,
          cancel_requested: false,
        },
      ],
      fills: [
        {
          event_id: 'evt-1',
          day: '2026-12-21',
          command: 'cmd-1',
          decision: 'dec-1',
          symbol: '159780.SZ',
          name: '科创创业ETF',
          side: 'buy',
          quantity: 100,
          price_cny: '0.746',
          amount_cny: '74.60',
          fee_cny: '5.01',
          order_fee_cny: '5.01',
          shared: false,
        },
      ],
      daily: [
        {
          date: '2026-12-21',
          cash_cny: '999920.39',
          market_value_cny: '100000.00',
          equity_cny: '1099920.39',
          pnl_cny: '-79.61',
          pnl_pct: '-0.01',
          unrealized_cny: '-79.61',
          realized_cny: '0.00',
          valuation_complete: true,
          position_count: 1,
          buy_count: 1,
          sell_count: 0,
          fill_count: 1,
          fees_cny: '5.01',
          turnover_cny: '74.60',
        },
        {
          date: '2026-12-22',
          cash_cny: '999920.39',
          market_value_cny: '102000.00',
          equity_cny: '1101920.39',
          pnl_cny: '1920.39',
          pnl_pct: '0.17',
          unrealized_cny: '1920.39',
          realized_cny: '0.00',
          valuation_complete: true,
          position_count: 1,
          buy_count: 0,
          sell_count: 0,
          fill_count: 0,
          fees_cny: '0.00',
          turnover_cny: '0.00',
        },
      ],
    },
  ],
})

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  clients.push(client)
  render(
    <QueryClientProvider client={client}>
      <StrategyAllocationPanel groupId="guanheng" strategyId="manual" />
    </QueryClientProvider>,
  )
}

it('展示分账汇总、持仓成本价、委托及成交并支持仅当日筛选', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(payload()))))
  mount()

  expect(await screen.findByRole('heading', { name: '策略分账账本' })).toBeVisible()
  expect(screen.queryByText(/guanheng\/manual/)).not.toBeInTheDocument()
  expect(screen.getByText('0.751')).toHaveAttribute('title', '0.751010')
  expect(screen.getByText('0.76')).toBeVisible()
  expect(screen.getByText('8.99').closest('td')).toHaveClass('financial-gain')
  expect(screen.getByText('+1.20%')).toHaveClass('financial-gain')
  expect(screen.getByText('+0.17%')).toHaveClass('financial-gain')

  fireEvent.click(screen.getByRole('tab', { name: /委托记录（2）/ }))
  expect(screen.getByText('B-1')).toBeVisible()
  expect(screen.getByText('B-2')).toBeVisible()

  fireEvent.click(screen.getByLabelText(/仅当日/))
  expect(screen.queryByText('B-1')).not.toBeInTheDocument()
  expect(screen.getByText('B-2')).toBeVisible()

  fireEvent.click(screen.getByRole('tab', { name: /成交记录（1）/ }))
  expect(screen.getByText('当日暂无成交记录。')).toBeVisible()

  fireEvent.click(screen.getByLabelText(/仅当日/))
  const table = screen.getByRole('table')
  expect(within(table).getByText('5.01')).toBeVisible()
  expect(within(table).getByText('独立')).toBeVisible()
})
