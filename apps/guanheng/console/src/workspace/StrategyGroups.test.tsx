import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, test, vi } from 'vitest'
import type { ComponentProps } from 'react'
import { StrategyGroups, useStrategyGroups } from './StrategyGroups'
import { request } from './WtRunControls'

afterEach(cleanup)

vi.mock('./WtRunControls', async importOriginal => {
  const actual = await importOriginal<typeof import('./WtRunControls')>()
  return { ...actual, request: vi.fn() }
})

function ManagedGroups(props: Omit<ComponentProps<typeof StrategyGroups>, 'directory'>) {
  return <StrategyGroups {...props} directory={useStrategyGroups()} />
}

test('新建组合只保存成员与计划，不发启动请求', async () => {
  const choose = vi.fn()
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['demo'], groups: {} })
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="demo" choose={choose} strategies={[{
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
      members: [{ name: 'two', strategy: 'dual', parameters: {}, instruments: ['SSE.ETF.510300'] }] }))
  expect(http.mock.calls.every(c => c[0].startsWith('strategy-control/groups'))).toBe(true)
})

test('成员分账金额单独录入，不能被 JSON 覆盖', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['paper'], groups: {} })
  const onDefinitionChange = vi.fn()
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="paper" choose={vi.fn()} onDefinitionChange={onDefinitionChange} strategies={[{
      id: 'dual_thrust_etf', name: 'Dual', instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null,
      parameters: { initial_cash: { label: '分账', type: 'number', default: 0 } },
    }]} />
  </QueryClientProvider>)
  fireEvent.click(await screen.findByText('新建组合'))
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: '分账测试' } })
  fireEvent.click(screen.getByText('添加策略实例'))
  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'B' } })
  const cash = screen.getByLabelText('本地仿真分账初始资金（元）') as HTMLInputElement
  fireEvent.change(cash, { target: { value: '123.456' } })
  expect(cash.checkValidity()).toBe(false)
  fireEvent.change(cash, { target: { value: '123.45' } })
  expect(cash.checkValidity()).toBe(true)
  for (const value of ['[]', 'null', '123', '"text"']) {
    fireEvent.change(screen.getByLabelText('参数覆盖（JSON）'), { target: { value } })
    fireEvent.click(screen.getByText('保存组合'))
    expect(await screen.findByRole('alert')).toHaveTextContent('成员参数须为 JSON 对象')
  }
  expect(onDefinitionChange).not.toHaveBeenCalled()
  expect(http.mock.calls.some(call => call[1] === 'PUT' && call[0].endsWith('/paper'))).toBe(false)
  fireEvent.change(screen.getByLabelText('参数覆盖（JSON）'), { target: { value: '{"initial_cash":999}' } })
  fireEvent.click(screen.getByText('保存组合'))
  await waitFor(() => expect(http).toHaveBeenCalledWith('strategy-control/groups/paper', 'PUT',
    expect.objectContaining({ members: [{ name: 'B', strategy: 'dual_thrust_etf', parameters: { initial_cash: 123.45 }, instruments: ['SSE.ETF.510300'] }] })))
  expect(onDefinitionChange).toHaveBeenCalledOnce()
})

test('组合与模板选择器标注 wtpy/wtgo，且成员策略仅过滤同运行时 CTA', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({
    slots: ['demo', 'go_slot'],
    groups: {
      demo: { name: 'Python组', strategy: 'py_cta', revision: 'r1', guard: false, weekdays: '0111110', members: [] },
    },
  })
  const strategies = [
    { id: 'py_cta', name: 'PyCTA', engine: 'cta', runtime: 'wtpy' as const, instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null },
    { id: 'go_cta_a', name: 'GoCTA_A', engine: 'cta', runtime: 'wtgo' as const, instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null },
    { id: 'go_cta_b', name: 'GoCTA_B', engine: 'cta', runtime: 'wtgo' as const, instruments: ['SSE.ETF.510500'], multi_instance: false, unavailable: null },
    { id: 'go_hft', name: 'GoHFT', engine: 'hft', runtime: 'wtgo' as const, instruments: ['CFFEX.IF.HOT'], multi_instance: true, unavailable: null },
  ]
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="demo" choose={vi.fn()} strategies={strategies} />
  </QueryClientProvider>)

  const groupSelect = await screen.findByLabelText('受管组合')
  expect(within(groupSelect).getByRole('option', { name: 'Python组 [wtpy] · demo' })).toBeInTheDocument()
  expect(screen.getByText('py_cta [wtpy] · 1 个成员')).toBeVisible()

  fireEvent.click(screen.getByText('新建组合'))
  const templateSelect = screen.getByLabelText('策略模板')
  expect(within(templateSelect).getByRole('option', { name: '[wtpy] PyCTA · cta' })).toBeInTheDocument()
  expect(within(templateSelect).getByRole('option', { name: '[wtgo] GoCTA_A · cta' })).toBeInTheDocument()

  fireEvent.change(templateSelect, { target: { value: 'go_cta_a' } })
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: 'Go组合' } })
  fireEvent.click(screen.getByText('添加策略实例'))

  const memberSelect = screen.getByLabelText('成员策略')
  const optionLabels = Array.from((memberSelect as HTMLSelectElement).options).map(o => o.textContent)
  expect(optionLabels).toEqual(['[wtgo] GoCTA_A', '[wtgo] GoCTA_B'])

  expect(screen.getByLabelText('WT 标的')).toHaveValue('SSE.ETF.510300')
  fireEvent.change(memberSelect, { target: { value: 'go_cta_b' } })
  expect(screen.getByLabelText('WT 标的')).toHaveValue('SSE.ETF.510500')
  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'm2' } })
  fireEvent.click(screen.getByText('保存组合'))

  await waitFor(() => expect(http).toHaveBeenCalledWith('strategy-control/groups/go_slot', 'PUT',
    expect.objectContaining({
      strategy: 'go_cta_a',
      members: [expect.objectContaining({ name: 'm2', strategy: 'go_cta_b', instruments: ['SSE.ETF.510500'] })],
    })))
})

test('非 multi_instance 的 CTA 模板可添加同运行时兄弟 CTA，但不能重复选自身且 HFT 不能添加成员', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['slot1'], groups: {} })
  const strategies = [
    { id: 'cta_single', name: 'SingleCTA', engine: 'cta', runtime: 'wtpy' as const, instruments: ['SSE.ETF.510300'], multi_instance: false, unavailable: null },
    { id: 'cta_sib', name: 'SiblingCTA', engine: 'cta', runtime: 'wtpy' as const, instruments: ['SZSE.ETF.159915'], multi_instance: false, unavailable: null },
    { id: 'hft_tpl', name: 'HFT', engine: 'hft', runtime: 'wtpy' as const, instruments: ['CFFEX.IF.HOT'], multi_instance: true, unavailable: null },
  ]
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="slot1" choose={vi.fn()} strategies={strategies} />
  </QueryClientProvider>)

  fireEvent.click(await screen.findByText('新建组合'))
  const templateSelect = screen.getByLabelText('策略模板')

  fireEvent.change(templateSelect, { target: { value: 'hft_tpl' } })
  expect(screen.queryByText('添加策略实例')).toBeNull()

  fireEvent.change(templateSelect, { target: { value: 'cta_single' } })
  expect(screen.getByText('添加策略实例')).toBeEnabled()
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: '异构CTA' } })
  fireEvent.click(screen.getByText('添加策略实例'))

  expect(screen.getByLabelText('WT 标的')).toHaveValue('SZSE.ETF.159915')
  expect(screen.queryByLabelText('成员策略')).toBeNull()
  expect(screen.queryByText('添加策略实例')).toBeNull()

  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'sib1' } })
  fireEvent.click(screen.getByText('保存组合'))

  await waitFor(() => expect(http).toHaveBeenCalledWith('strategy-control/groups/slot1', 'PUT',
    expect.objectContaining({
      strategy: 'cta_single',
      members: [expect.objectContaining({ name: 'sib1', strategy: 'cta_sib', instruments: ['SZSE.ETF.159915'] })],
    })))
})

test('切换成员策略时保留用户手动编辑的 WT 标的', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({ slots: ['go_slot'], groups: {} })
  const strategies = [
    { id: 'go_cta_a', name: 'GoCTA_A', engine: 'cta', runtime: 'wtgo' as const, instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null },
    { id: 'go_cta_b', name: 'GoCTA_B', engine: 'cta', runtime: 'wtgo' as const, instruments: ['SSE.ETF.510500'], multi_instance: false, unavailable: null },
  ]
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="go_slot" choose={vi.fn()} strategies={strategies} />
  </QueryClientProvider>)

  fireEvent.click(await screen.findByText('新建组合'))
  fireEvent.change(screen.getByLabelText('组合名称'), { target: { value: '自定义标的' } })
  fireEvent.click(screen.getByText('添加策略实例'))
  expect(screen.getByLabelText('WT 标的')).toHaveValue('SSE.ETF.510300')

  fireEvent.change(screen.getByLabelText('WT 标的'), { target: { value: 'SZSE.ETF.159915' } })
  fireEvent.change(screen.getByLabelText('成员策略'), { target: { value: 'go_cta_b' } })
  expect(screen.getByLabelText('WT 标的')).toHaveValue('SZSE.ETF.159915')

  fireEvent.change(screen.getByLabelText('成员编号'), { target: { value: 'm2' } })
  fireEvent.click(screen.getByText('保存组合'))
  await waitFor(() => expect(http).toHaveBeenCalledWith('strategy-control/groups/go_slot', 'PUT',
    expect.objectContaining({
      strategy: 'go_cta_a',
      members: [expect.objectContaining({ name: 'm2', strategy: 'go_cta_b', instruments: ['SZSE.ETF.159915'] })],
    })))
})

test('编辑主策略缺失的已保存组合时不显示添加策略实例按钮', async () => {
  const http = vi.mocked(request)
  http.mockResolvedValue({
    slots: ['orphan'],
    groups: {
      orphan: { name: '孤儿组', strategy: 'missing_tpl', runtime: 'unknown', revision: 'r1', guard: false, weekdays: '0111110', members: [] },
    },
  })
  const strategies = [
    { id: 'py_cta', name: 'PyCTA', engine: 'cta', runtime: 'wtpy' as const, instruments: ['SSE.ETF.510300'], multi_instance: true, unavailable: null },
  ]
  render(<QueryClientProvider client={new QueryClient()}>
    <ManagedGroups enabled primary="orphan" choose={vi.fn()} strategies={strategies} />
  </QueryClientProvider>)

  expect(await screen.findByText('missing_tpl [unknown] · 1 个成员')).toBeVisible()
  fireEvent.click(screen.getByText('编辑组合'))
  expect(screen.queryByText('添加策略实例')).toBeNull()
})
