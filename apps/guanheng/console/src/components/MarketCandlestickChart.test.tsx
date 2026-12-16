import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import type { MarketChartBundle } from '../types'
import { MarketCandlestickChart } from './MarketCandlestickChart'

const chart = vi.hoisted(() => ({ setOption: vi.fn(), getOption: vi.fn(), dispose: vi.fn(), resize: vi.fn() }))
vi.mock('echarts/core', async importOriginal => ({
  ...await importOriginal<typeof import('echarts/core')>(), init: vi.fn(() => chart),
}))
afterEach(() => { cleanup(); vi.clearAllMocks() })

test('分钟线在图内缩放，到窗口边界后才请求更大的区间，刷新保留缩放位置', () => {
  chart.getOption.mockReturnValue({ dataZoom: [{ start: 20, end: 100 }] })
  const expand = vi.fn(() => true)
  const bundle = {
    symbol: '510300.SH', period: '1m', schema_version: '1.4', data_available: true,
    minute_window: { first_day: '2026-12-09', last_day: '2026-12-09', previous_before: null },
    candles: [{ occurred_at: '2026-12-09T01:30:00Z', open: 4, close: 4, high: 4, low: 4, volume: 100 }],
  } as MarketChartBundle
  const { rerender } = render(<MarketCandlestickChart bundle={bundle} visibleCount="all" intradayCandles onExpandRange={expand} />)
  const plot = screen.getByLabelText(/510300.SH 1m K 线/)
  expect(chart.setOption.mock.lastCall?.[0].dataZoom[0].zoomOnMouseWheel).toBe(true)
  fireEvent.wheel(plot, { deltaY: 100 })
  expect(expand).not.toHaveBeenCalled()

  rerender(<MarketCandlestickChart bundle={bundle} visibleCount="all" intradayCandles onExpandRange={expand} loading />)
  expect(chart.setOption).toHaveBeenCalledOnce()
  rerender(<MarketCandlestickChart bundle={{ ...bundle }} visibleCount="all" intradayCandles onExpandRange={expand} />)
  expect(chart.dispose).not.toHaveBeenCalled()
  expect(chart.setOption.mock.lastCall?.[0].dataZoom[0]).toMatchObject({ start: 20, end: 100 })
  chart.getOption.mockReturnValue({ dataZoom: [{ start: 0, end: 100 }] })
  fireEvent.wheel(plot, { deltaY: -100 })
  expect(expand).not.toHaveBeenCalled()
  fireEvent.wheel(plot, { deltaY: 100 })
  expect(expand).toHaveBeenCalledOnce()
  rerender(<MarketCandlestickChart bundle={{ ...bundle, symbol: '600000.SH' }} visibleCount="all" intradayCandles />)
  expect(chart.setOption.mock.lastCall?.[0].dataZoom[0]).toMatchObject({ startValue: 0, endValue: 0 })
  expect(chart.setOption.mock.lastCall?.[1]).toEqual({ notMerge: true })
  rerender(<MarketCandlestickChart visibleCount="all" loading />)
  expect(chart.dispose).toHaveBeenCalledOnce()
})
