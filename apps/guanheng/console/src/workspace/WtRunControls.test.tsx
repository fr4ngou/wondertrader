import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'
import { BacktestLauncher, GroupControl } from './WtRunControls'

function Address() { return <output>{useLocation().search}</output> }
function show(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: {queries: {retry:false}} })
  render(<QueryClientProvider client={client}><MemoryRouter>{node}<Address /></MemoryRouter></QueryClientProvider>)
  return client
}
afterEach(() => {cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals()})

test('选择 HFT 并提交所选日期，完成后打开回执指定的报告', async () => {
  const submit = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (path, options) => {
    if (path.endsWith('/backtest-jobs')) return Response.json([
      {id:'dual_thrust_etf',name:'CTA',unavailable:null},{id:'hft_if',name:'HFT',engine:'hft',entry:'custom_bt.py',unavailable:null,start:'2021-01-04',end:'2021-01-04',
        instruments:['CFFEX.IF.HOT'],benchmarks:[],parameters:{freq:{label:'间隔',type:'integer',default:10}}}])
    if (options.method === 'PUT') { submit(JSON.parse(options.body)); return Response.json({state:'running'}) }
    return Response.json({state:'completed',run_id:'a'.repeat(32)})
  }))
  const cache = show(<BacktestLauncher />)
  fireEvent.click(screen.getByRole('button',{name:'新建回测'}))
  await screen.findByRole('option',{name:'HFT'})
  fireEvent.change(screen.getByLabelText('回测策略'), {target:{value:'hft_if'}})
  expect(screen.getByText('custom_bt.py')).toBeVisible()
  fireEvent.change(screen.getByLabelText('间隔'), {target:{value:'12'}})
  fireEvent.click(screen.getByRole('button',{name:'运行回测'}))
  await waitFor(() => expect(submit).toHaveBeenCalledWith({strategy:'hft_if',start:'2021-01-04',end:'2021-01-04',instruments:['CFFEX.IF.HOT'],benchmarks:[],parameters:{freq:12}}))
  expect(await screen.findByText('?run='+'a'.repeat(32))).toBeVisible()
  cache.clear()
})

test('用户取消不提交组合操作；确认后发送当前组名并刷新', async () => {
  const sent = vi.fn(), refresh = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_path, options) => {
    if (options.method === 'POST') sent(JSON.parse(options.body))
    return Response.json({enabled:true})
  }))
  const confirm = vi.spyOn(window,'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  const cache = show(<GroupControl group="sim-demo" running={false} refresh={refresh} />)
  const start = screen.getByRole('button',{name:'启动策略组'})
  await waitFor(() => expect(start).toBeEnabled())
  fireEvent.click(start)
  expect(sent).not.toHaveBeenCalled()
  fireEvent.click(start)
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce())
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(sent).toHaveBeenCalledExactlyOnceWith({group_id:'sim-demo',action:'start'})
  cache.clear()
})

test('尚无策略组时可以选择清单，修改在线参数再确认启动', async () => {
  const sent = vi.fn()
  vi.spyOn(window,'confirm').mockReturnValue(true)
  vi.stubGlobal('fetch',vi.fn(async (_path, options) => {
    if (options.method === 'POST') sent(JSON.parse(options.body))
    return Response.json({enabled:true,group_id:'new-group',strategies:[{id:'hft_if',name:'IF 示例',entry:'run.py',
      instruments:['CFFEX.IF.HOT'],benchmarks:[],parameters:{offset:{type:'integer',default:0,label:'报价偏移'}}}]})
  }))
  const cache = show(<GroupControl running={null} refresh={() => {}} />)
  const button = screen.getByRole('button',{name:'启动策略组'})
  expect(button).toBeDisabled()
  fireEvent.change(await screen.findByLabelText('在线策略'),{target:{value:'hft_if'}})
  fireEvent.change(screen.getByLabelText('报价偏移'),{target:{value:'2'}})
  expect(sent).not.toHaveBeenCalled()
  fireEvent.click(button)
  await waitFor(() => expect(sent).toHaveBeenCalledWith({action:'start',group_id:'new-group',strategy:'hft_if',
    parameters:{offset:2},instruments:['CFFEX.IF.HOT'],benchmarks:[]}))
  cache.clear()
})
