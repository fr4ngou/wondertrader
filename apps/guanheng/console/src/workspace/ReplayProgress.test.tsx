import { render, screen } from '@testing-library/react'
import { test, expect } from 'vitest'
import { ReplayProgress } from './ReplayProgress'

test('运行期采样区分持仓浮动与 CTA 资金口径', () => {
  const points: [string, number][] = [['202401020945', 3], ['202401021210', 4]]
  const { rerender, unmount } = render(<ReplayProgress sample={{ percent: 40, metric:'floating', points }} />)
  expect(screen.getByText(/不含平仓和手续费/)).toBeVisible()
  expect(screen.getByRole('progressbar')).toHaveValue(40)
  expect(screen.getByRole('img', {name:'运行中盈亏曲线'})).toBeVisible()
  rerender(<ReplayProgress sample={{ percent: 50, metric:'net', points }} />)
  expect(screen.getByText(/策略累计净盈亏/)).toBeVisible()
  expect(screen.queryByText(/不含平仓和手续费/)).toBeNull()
  unmount()
})
