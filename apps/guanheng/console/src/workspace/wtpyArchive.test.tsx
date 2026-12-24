import { QueryClientProvider, QueryClient } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { fetchReadJson } from '../api'
import { fetchBacktestArchiveSummaries, WTPY_ARCHIVE_SCOPE } from './backtestApi'
import { fetchWtpyArchive } from './wtpyArchiveApi'
import WtpyArchiveReport from './WtpyArchiveReport'

vi.mock('../api', () => ({ fetchReadJson: vi.fn() }))
vi.mock('./BacktestVisualChart', () => ({ default: () => <div>资金图</div> }))
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.unstubAllGlobals() })
const entry = { run_id: '1'.repeat(32), owner_id: null, request_id: null, receipt_sha256: 'a'.repeat(64),
  report_sha256: 'a'.repeat(64), record_count: 2, scope: WTPY_ARCHIVE_SCOPE,
  configuration: {label: 'wtpy 研究回测', name: 'wtpy', start: 202401020930, end: 202401031500, session_sha256: 'c'.repeat(64), max_seconds: null},
  summary: {strategy: {id: 'demo', version: '1'}, initial_capital_cny: '10000'} }
const report = { schema: 'guanheng.wtpy-backtest-view.v1', run_id: entry.run_id, receipt_sha256: entry.receipt_sha256,
  strategy: entry.summary.strategy, initial_capital_cny: '10000', source: 'qmt_proxy', points: [['20240102', '10000'], ['20240103', '9999.550']],
  funds: [{date:'20240102',closeprofit:'0',positionprofit:'0',dynbalance:'0',fee:'0'},
    {date:'20240103',closeprofit:'0',positionprofit:'0',dynbalance:'-0.450',fee:'0.450'}],
  trades: {total:1,offset:0,items:[{index:0,date:'20240103',time:'202401030930',symbol:'SSE.ETF.510300',
    side:'BUY', direction:'LONG', action:'OPEN', price:'3.10350', quantity:'100', fee_cny:'0.450', tag:'test', barno:'103'}]} }

test('操作者没有策略权限时，报告只提供返回配置入口', async () => {
  vi.mocked(fetchReadJson).mockResolvedValue(report)
  const fetchControl = vi.fn()
  vi.stubGlobal('fetch', fetchControl)
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><MemoryRouter>
    <WtpyArchiveReport entry={entry} mainSelector={null} />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole('link', { name: '返回策略配置' })).toBeVisible()
  expect(screen.queryByRole('link', { name: '用本次参数启动在线' })).toBeNull()
  expect(fetchControl).not.toHaveBeenCalled()
  client.clear()
})

test.each([
  { group: 'other+1', enabled: true, allowed: true },
  { group: 'other+1', enabled: false, allowed: false },
  { group: '', enabled: false, allowed: true },
  { group: '', enabled: true, allowed: false, unavailable: '缺少本机部署' },
  { group: '', enabled: true, allowed: false, version: '2' },
])('报告启动授权：%o', async ({ group, enabled, allowed, unavailable, version }) => {
  const portfolio = group ? {
    snapshot: { strategy: 'demo', strategy_version: '1', parameters: {}, portfolio_id: group, group_revision: 'rev', members: [] },
    initial: 10000000, equity: 10000000, pnl: 0, max_drawdown: 0, unexecuted_qty: 0, conflict_qty: 0, orders: [], members: {},
    reconciliation: { group_total_filled_qty: 0, member_allocated_filled_qty: 0, residual: 0 },
  } : undefined
  vi.mocked(fetchReadJson).mockResolvedValue({ ...report, portfolio })
  const control = { enabled, strategies: [{ id: 'demo', strategy_version: version ?? '1', unavailable: unavailable ?? null }] }
  const fetchControl = vi.fn(async () => Response.json(control))
  vi.stubGlobal('fetch', fetchControl)
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><MemoryRouter>
    <WtpyArchiveReport entry={entry} mainSelector={null} onOnline={vi.fn()} />
  </MemoryRouter></QueryClientProvider>)
  if (allowed) {
    expect(await screen.findByRole('link', { name: '用本次参数启动在线' })).toBeVisible()
  } else {
    expect(await screen.findByText('缺少对应在线版本或部署权限')).toBeVisible()
    expect(screen.queryByRole('link', { name: '用本次参数启动在线' })).toBeNull()
  }
  expect(fetchControl).toHaveBeenCalledWith('/v1/ui/strategy-control' + (group ? '?group_id=other%2B1' : ''), expect.anything())
  expect(client.getQueryData(group ? ['strategy-control', group] : ['strategy-control'])).toEqual(control)
  client.clear()
})

test('无安装所有者的条目仅可进入 wtpy 目录', async () => {
  const index = {schema:'nbw-archive-summary-index-v1',runs:[entry],invalid_receipts:0,unarchived_runs:0,scope:'backtest'}
  vi.mocked(fetchReadJson).mockResolvedValueOnce(index).mockResolvedValueOnce({...index, runs:[{...entry,scope:'isolated-raw-BT'}]})
  expect((await fetchBacktestArchiveSummaries()).runs).toEqual([entry])
  await expect(fetchBacktestArchiveSummaries()).rejects.toThrow('格式或身份无效')
})

test('展示原值并可选择日末资金和翻页查看同收据全部成交', async () => {
  const row = report.trades.items[0]
  vi.mocked(fetchReadJson).mockResolvedValueOnce({...report, trades:{offset:0,total:51,items:
    Array.from({length:50}, (_, index) => ({...row, index}))}})
    .mockResolvedValueOnce({...report,trades:{offset:50,total:51,items:[{...row,index:50,tag:'last'}]}})
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} mainSelector={null} /></QueryClientProvider>)
  const funds = await screen.findByRole('region',{name:'原生资金明细'})
  expect(within(funds).getByText('9999.550')).toBeVisible()
  fireEvent.change(screen.getByLabelText('选择资金日期'), {target:{value:'20240102'}})
  expect(within(funds).getByText('10000')).toBeVisible()
  const table = screen.getByRole('region',{name:'原生逐笔成交表'})
  expect(screen.queryByText('正在读取成交…')).toBeNull()
  expect(within(table).getAllByText('3.10350')).toHaveLength(50)
  fireEvent.click(screen.getByRole('button',{name:'成交下一页'}))
  expect(await screen.findByText('last')).toBeVisible()
  expect(vi.mocked(fetchReadJson).mock.calls.at(-1)?.[0]).toContain('offset=50&limit=50')
  client.clear()
})

test('拒绝其它收据、错日及错序成交', async () => {
  for (const result of [{...report,receipt_sha256:'b'.repeat(64)}, {...report,points:[...report.points].reverse()},
    {...report,trades:{...report.trades,items:[{...report.trades.items[0],index:1}]}}]) {
    vi.mocked(fetchReadJson).mockResolvedValueOnce(result)
    await expect(fetchWtpyArchive(entry,0)).rejects.toThrow('格式或身份无效')
  }
})

const v2 = {
  ...report, schema: 'guanheng.wtpy-backtest-view.v2', display_name: '普通单 ETF 策略', source: 'wtpy_callback',
  provenance: { kind: 'local_csv', adjustment: 'none', history_start: 20231220, history_end: 20240103,
    snapshot_sha256: 'd'.repeat(64), fees_sha256: 'e'.repeat(64), parameters: { period: 'd1' } },
  configuration: { start: entry.configuration.start, end: entry.configuration.end, porter_sha256: 'f'.repeat(64) },
  datasets: { positions: 1, closes: 0, signals: 1, decisions: 1 },
}
const dataPage = (dataset: string, items: object[]) => ({ run_id: entry.run_id, receipt_sha256: entry.receipt_sha256,
  dataset, offset: 0, total: items.length, items })
const pos = {date: '20240103', code: 'SSE.ETF.510300', volume: '100', closeprofit: '0', dynprofit: '8.22'}
const signal = {gentime: '202401021500', code: 'SSE.ETF.510300', target: '100', sigprice: '3.103500', usertag: 'entry'}
const close = {code:'SSE.ETF.510300',direct:'LONG',opentime:'202401020930',openprice:'3.2',closetime:'202401031500',
  closeprice:'3.3',qty:'100',profit:'10',maxprofit:'12',maxloss:'-4',totalprofit:'10',entertag:'first',exittag:'sell',openbarno:'1',closebarno:'2'}

test('八 ETF 本地归档显示 WT 本地 DSB 读取通道', async () => {
  vi.mocked(fetchReadJson).mockResolvedValueOnce({ ...v2, display_name: '八 ETF 共振', source: 'wt_local',
    provenance: { ...v2.provenance, kind: 'local_archive' },
    datasets: { positions: null, closes: null, signals: null, decisions: null } })
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} mainSelector={null} /></QueryClientProvider>)
  fireEvent.click(await screen.findByText('行情来源与运行参数'))
  expect(screen.getByText('WT 本地 DSB')).toBeVisible()
  expect(screen.getByText('本地冻结归档', { exact: true })).toBeVisible()
  client.clear()
})

test('普通策略显示本地行情口径和原生明细，缺少的决策区别于空表', async () => {
  vi.mocked(fetchReadJson).mockResolvedValueOnce({...v2, datasets: {...v2.datasets, decisions: null}})
    .mockResolvedValueOnce(dataPage('positions', [pos])).mockResolvedValueOnce(dataPage('signals', [signal]))
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} mainSelector={null} /></QueryClientProvider>)
  expect(await screen.findByText(/普通单 ETF 策略.*本地 CSV/)).toBeVisible()
  fireEvent.click(screen.getByText('行情来源与运行参数'))
  expect(screen.getByText('wtpy 回调')).toBeVisible()
  expect(screen.getByText('2023-12-20 至 2024-01-03')).toBeVisible()
  expect(await screen.findByText('8.22')).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'信号（1）'}))
  expect(await screen.findByText('3.103500')).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'平仓明细（0）'}))
  expect(screen.getByText('已归档，平仓明细共 0 条。')).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'策略决策'}))
  expect(screen.getByText('本报告未提供策略决策。')).toBeVisible()
  expect(vi.mocked(fetchReadJson)).toHaveBeenCalledTimes(3)
  client.clear()
})

test('有平仓和决策时完整显示原始成交周期及策略公开记录', async () => {
  vi.mocked(fetchReadJson).mockResolvedValueOnce({...v2,datasets:{...v2.datasets,positions:null,closes:1}})
    .mockResolvedValueOnce(dataPage('closes',[close]))
    .mockResolvedValueOnce(dataPage('decisions',[{trading_date:20240103,status:'ready',reason:'突破',
      result:{targets:{'510300.SH':0.20},exit_paths:{'510050.SH':'trailing_exit'}}}]))
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} mainSelector={null} /></QueryClientProvider>)
  fireEvent.click(await screen.findByRole('button',{name:'平仓明细（1）'}))
  expect(await screen.findByText('sell')).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'策略决策（1）'}))
  expect(await screen.findByText('20%')).toBeVisible()
  expect(screen.getByText(/退出路径.*trailing_exit/)).toBeVisible()
  expect(screen.getByText(/原因.*突破/)).toBeVisible()
  client.clear()
})

test('新报告可与旧 wtpy 报告按各自来源和本金比对', async () => {
  const other = {...entry,run_id:'3'.repeat(32),receipt_sha256:'4'.repeat(64)}
  vi.mocked(fetchReadJson).mockImplementation(async input => {
    if (String(input).includes(other.run_id)) return {...report,run_id:other.run_id,receipt_sha256:other.receipt_sha256}
    if (String(input).includes('/positions?')) return dataPage('positions',[pos])
    return v2
  })
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} comparison={other} mainSelector={null} /></QueryClientProvider>)
  expect(await screen.findByRole('heading',{name:'累计收益率对比'})).toBeVisible()
  expect(screen.getByText('主报告与对比报告的运行条件')).toBeVisible()
  const origins = screen.getByRole('rowheader',{name:'行情来源'}).closest('tr')!
  expect(within(origins).getByText('本地 CSV')).toBeVisible()
  expect(within(origins).getByText('未记录')).toBeVisible()
  client.clear()
})

test('HFT 原生结果展示累计盈亏、毫秒成交时间及原始信号列', async () => {
  const hftEntry = {...entry, summary: {...entry.summary!, initial_capital_cny: null}}
  const hft = {...v2, native_engine: 'HFT', initial_capital_cny: null,
    configuration: {...v2.configuration, porter_sha256: null},
    datasets: {...v2.datasets, positions: null},
    trades: {...v2.trades, items: v2.trades.items.map(row => ({...row, time: row.time + '00123', barno: null}))}}
  vi.mocked(fetchReadJson).mockResolvedValueOnce(hft).mockResolvedValueOnce(
    dataPage('signals', [{time:'20240103.930.123',action:'+1',position:'1',price:'5228.2'}]))
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={hftEntry} mainSelector={null} /></QueryClientProvider>)
  expect(await screen.findByRole('heading',{name:'累计净盈亏'})).toBeVisible()
  expect(screen.getByText(hft.trades.items[0].time)).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'信号（1）'}))
  expect(await screen.findByText('20240103.930.123')).toBeVisible()
  client.clear()
})

test('同次回放的买卖点联动交易日和原生表格，不查询当前行情', async () => {
  const replay = {
    period:'d1', unmatched:0, series:{
      'SSE.ETF.510300': { bars:[['20240102',3,4,2,3], ['20240103',3,5,2,4]], markers:{'20240103':{buy:1,sell:0,first:0}} },
      'SSE.ETF.510050': { bars:[['20240102',1,2,1,2]], markers:{} },
    },
  }
  vi.mocked(fetchReadJson).mockResolvedValueOnce({...v2, replay, datasets:{positions:null,closes:null,signals:null,decisions:null}})
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><WtpyArchiveReport entry={entry} mainSelector={null} /></QueryClientProvider>)
  const chart = await screen.findByRole('region',{name:'回放行情与成交'})
  fireEvent.click(within(chart).getByRole('button', {name:'2024-01-02'}))
  expect(screen.getByLabelText('选择资金日期')).toHaveValue('20240102')
  fireEvent.change(within(chart).getByLabelText('成交时刻'), {target:{value:'20240103'}})
  expect(screen.getByLabelText('选择资金日期')).toHaveValue('20240103')
  expect(screen.getByText('3.10350').closest('tr')).toHaveAttribute('aria-selected','true')
  fireEvent.change(within(chart).getByLabelText('标的'), {target:{value:'SSE.ETF.510050'}})
  expect(within(chart).getByText(/所选日期无行情/)).toBeVisible()
  expect(vi.mocked(fetchReadJson)).toHaveBeenCalledTimes(1)
  client.clear()
})


test('单策略 v2 报告只有一个在线启动入口', async () => {
  vi.mocked(fetchReadJson).mockResolvedValue({ ...v2, datasets: { ...v2.datasets, positions: null } })
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ enabled: true, strategies: [{ id: 'demo', strategy_version: '1' }] })))
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><MemoryRouter>
    <WtpyArchiveReport entry={entry} mainSelector={null} onOnline={vi.fn()} researchStrategy="demo" />
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole('link', { name: '用本次参数启动在线' })).toBeVisible()
  expect(screen.queryByText('带入在线预览')).toBeNull()
  client.clear()
})

test('组合归档结构损坏时返回明确错误', async () => {
  vi.mocked(fetchReadJson).mockResolvedValue({ ...v2, portfolio: { members: null } })
  await expect(fetchWtpyArchive(entry, 0)).rejects.toThrow('格式或身份无效')
})
