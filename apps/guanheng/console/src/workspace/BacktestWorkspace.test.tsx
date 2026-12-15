import { afterEach, expect, test, vi, beforeEach } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import BacktestWorkspace from './BacktestWorkspace'
import * as api from './backtestApi'
import * as performance from './backtestPerformanceApi'
import * as catalog from './strategyCatalogApi'
import type { WtpyReportV2 } from './wtpyArchiveApi'
import fixture from './backtest-performance.fixture.json'

vi.mock('./backtestApi', async original => ({ ...await original<typeof api>(), fetchBacktestArchiveSummaries: vi.fn() }))
vi.mock('./backtestPerformanceApi', async original => ({ ...await original<typeof performance>(), fetchBacktestPerformance: vi.fn() }))
vi.mock('./strategyCatalogApi', async original => ({ ...await original<typeof catalog>(), fetchStrategyCatalog: vi.fn() }))
vi.mock('./BacktestVisualChart', () => ({ default: () => <div aria-label="资金图" /> }))
const analysisModule = vi.hoisted(() => ({ loads: 0 }))
vi.mock('./BacktestPerformance', () => { analysisModule.loads++; return ({ default: ({entry, entries, mainSelector, initialComparison}: {entry: api.ArchiveEntry; entries:api.ArchiveEntry[];mainSelector:import('react').ReactNode;initialComparison:string}) =>
    <div><h1>回测分析</h1>{mainSelector}<span>可选{entries.length}</span><span>{entry.run_id}</span><span>对比{initialComparison}</span></div> }) })

const clients: QueryClient[] = []
const current = {strategy_id:'resonance-regime-v1',strategy_version:'1.1.2',display_name:'共振策略',description:'当前策略',historical_versions:[]}
const summary = (version='1.1.2', id='resonance-regime-v1') => ({strategy:{id,version},initial_capital_cny:fixture.left.metrics.initial_capital_cny})
const left = {...fixture.left_entry,summary:summary()}
const right = {...fixture.right_entry,summary:summary()}
const extra = {...left,run_id:'3'.repeat(32),receipt_sha256:'4'.repeat(64)}
const index = (runs:api.ArchiveEntry[]):api.ArchiveSummaryIndex => ({schema:'nbw-archive-summary-index-v1',runs,invalid_receipts:0,unarchived_runs:0,scope:'isolated-raw-BT'})

beforeEach(() => {
  vi.mocked(catalog.fetchStrategyCatalog).mockResolvedValue([current])
  vi.mocked(performance.fetchBacktestPerformance).mockImplementation(async entry => ({...fixture.left,run_id:entry.run_id,
    strategy:{id:entry.summary?.strategy.id??current.strategy_id,version:entry.summary?.strategy.version??current.strategy_version,algorithm_id:null}} as performance.BacktestPerformance))
})
afterEach(() => {cleanup();clients.splice(0).forEach(client=>client.clear());vi.resetAllMocks()})
function mount(path='/backtests', client=new QueryClient({defaultOptions:{queries:{retry:false}}})) {
  clients.push(client)
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><BacktestWorkspace /></MemoryRouter></QueryClientProvider>)
}

test('列表保持分析模块未加载，打开报告才加载完整视图',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left]))
  mount();await screen.findByRole('region',{name:'策略回测列表'})
  expect(analysisModule.loads).toBe(0)
  fireEvent.click(screen.getByRole('button',{name:'打开回测分析'}))
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
  expect(analysisModule.loads).toBe(1)
})

test('真实空目录保持空报告且只读',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([]))
  mount();expect(await screen.findByText('该策略暂无已保存的回测报告。')).toBeVisible()
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
  expect(screen.queryByRole('button',{name:/启动|保存/})).toBeNull()
})

test('目录和策略切换只读取归属，未打开报告不占完整绩效读池',async()=>{
  const old=Array.from({length:3},(_,i)=>({...left,run_id:String(i+4).repeat(32),summary:summary('0.9')}))
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left,right,...old]))
  vi.mocked(performance.fetchBacktestPerformance).mockReturnValue(new Promise(()=>{}))
  mount();expect(await screen.findByText('当前策略的回测 · 2 份已完成报告')).toBeVisible()
  expect(screen.getByRole('button',{name:'打开回测分析'})).toBeEnabled()
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('选择版本'),{target:{value:'resonance-regime-v1@0.9'}})
  expect(await screen.findByText('当前策略的回测 · 3 份已完成报告')).toBeVisible()
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('选择版本'),{target:{value:'resonance-regime-v1@1.1.2'}})
  fireEvent.click(screen.getByRole('button',{name:'打开回测分析'}))
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
  expect(screen.getByText('可选2')).toBeVisible()
})

test('主报告和对比选择先保留身份，打开分析才交给完整读取',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left,right,extra]))
  mount();await screen.findByText('当前策略的回测 · 3 份已完成报告')
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
  const compare=screen.getAllByRole('button',{name:'设为对比'}).find(button=>!(button as HTMLButtonElement).disabled)!
  fireEvent.click(compare)
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button',{name:'打开对比分析'}))
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
  expect(screen.getByText('可选3')).toBeVisible()
})

test('冷打开列表直接显示各报告收益、回撤和带缺口的收益曲线',async()=>{
  const report = {...left, summary: {...left.summary, performance: {
    total_return_pct: 28.16855, observed_max_drawdown_pct: 20.904506631892552,
    points: [[0, 0], [1, null], [2, 28.16855]] as [number, number | null][],
  }}}
  const zero = {...right, summary: {...right.summary, performance: {
    total_return_pct: 0, observed_max_drawdown_pct: 0, points: [[0, 0]] as [number, number | null][],
  }}}
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([report,zero,{...extra,summary:{...extra.summary,performance:null}}]))
  mount()
  expect(await screen.findByText('28.1686%')).toBeVisible()
  expect(screen.getByText('20.9045%')).toBeVisible()
  expect(screen.getAllByText('0%')).toHaveLength(2)
  expect(screen.getAllByText('未知')).toHaveLength(2)
  const charts=screen.getAllByRole('img',{name:'累计收益率小图'})
  expect(charts).toHaveLength(2)
  const chart=charts.find(image=>image.querySelectorAll('circle').length===2)!
  expect(chart.querySelectorAll('circle')).toHaveLength(2)
  expect(chart.querySelector('polyline')).toBeNull()
  expect(performance.fetchBacktestPerformance).not.toHaveBeenCalled()
})

test('单条归属失败保留其他报告，刷新目录可以恢复',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValueOnce(index([left,{...right,summary:null}])).mockResolvedValue(index([left,right]))
  mount();expect(await screen.findByRole('alert')).toHaveTextContent('1 份报告的归属读取失败')
  expect(await screen.findByText('当前策略的回测 · 已识别 1 份')).toBeVisible()
  fireEvent.click(screen.getByRole('button',{name:'重读报告目录'}))
  expect(await screen.findByText('当前策略的回测 · 2 份已完成报告')).toBeVisible()
})

test('同目录刷新失败保留成功列表和原完成身份',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValueOnce(index([left,right])).mockRejectedValue(new Error('unavailable'))
  mount();await screen.findByText('当前策略的回测 · 2 份已完成报告')
  fireEvent.click(screen.getByRole('button',{name:'刷新列表'}))
  expect(await screen.findByRole('alert')).toHaveTextContent('保留上次目录')
  expect(screen.getByRole('region',{name:'策略回测列表'})).toBeVisible()
})

test('归属决定历史版本，切换策略清除报告选择并保持目录名称',async()=>{
  const old={...extra,summary:summary('0.9')}
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left,right,old]))
  mount('/backtests?run='+left.run_id)
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
  fireEvent.change(screen.getByLabelText('选择版本'),{target:{value:'resonance-regime-v1@0.9'}})
  expect(await screen.findByText('当前策略的回测 · 1 份已完成报告')).toBeVisible()
  expect(screen.queryByRole('heading',{name:'回测分析'})).toBeNull()
  expect(screen.getByRole('option',{name:'共振策略'})).toBeInTheDocument()
  expect(screen.getByRole('option',{name:'v0.9 · 历史'})).toBeInTheDocument()
})

test('跨策略对比深链接仍要求重选，未知策略不借用其他结果',async()=>{
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left,{...right,summary:summary('2.0','other')}]))
  mount('/backtests?run='+left.run_id+'&compare='+right.run_id)
  expect(await screen.findByRole('button',{name:'重新选择对比报告'})).toBeVisible()
  expect(screen.queryByRole('heading',{name:'回测分析'})).toBeNull()
  fireEvent.click(screen.getByRole('button',{name:'重新选择对比报告'}))
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
})

test('没有活动策略时可从归属目录恢复历史报告；未知深链接明确失效',async()=>{
  vi.mocked(catalog.fetchStrategyCatalog).mockResolvedValue([])
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([left]))
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}})
  mount('/backtests?strategy=missing@1',client)
  expect(await screen.findByText('该策略当前不在目录中，请重新选择。')).toBeVisible()
  fireEvent.change(screen.getByLabelText('选择策略'),{target:{value:'resonance-regime-v1'}})
  expect(await screen.findByText('当前策略的回测 · 1 份已完成报告')).toBeVisible()
  await act(async()=>{client.setQueryData(['native-backtest-archive-summaries'],index([]))})
  expect(await screen.findByText('当前没有登记策略。')).toBeVisible()
  expect(screen.queryByRole('heading',{name:'回测分析'})).toBeNull()
})

test('未安装的普通 wtpy 策略仍由归档显示名称发现并列出报告', async () => {
  const ordinary = { ...extra, scope: api.WTPY_ARCHIVE_SCOPE,
    configuration: { ...extra.configuration, label: '普通 ETF 示例' }, summary: summary('1', 'ordinary-cta') }
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([ordinary]))
  mount()
  expect(await screen.findByText('当前策略的回测 · 1 份已完成报告')).toBeVisible()
  expect(screen.getByRole('option', {name:'普通 ETF 示例'})).toBeInTheDocument()
  expect(screen.getByLabelText('选择策略')).toHaveValue('ordinary-cta')
})

test('同一原版策略的新旧格式共享策略和版本，切换主报告进入对应的分析页', async () => {
  const strategyId = 'resonance-original-wt-351f9d5-stable'
  const version = '0.1.0a2'
  const original = {...current, strategy_id: strategyId, strategy_version: version, display_name: '共振原版'}
  const legacy = {...left, summary: summary(version, strategyId)}
  const migrated = {...right, scope: api.WTPY_ARCHIVE_SCOPE, summary: summary(version, strategyId)}
  vi.mocked(catalog.fetchStrategyCatalog).mockResolvedValue([original])
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([legacy, migrated]))
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}})
  client.setQueryData(['wtpy-backtest', migrated.run_id, migrated.receipt_sha256, 0], {
    schema:'guanheng.wtpy-backtest-view.v2', run_id:migrated.run_id, receipt_sha256:migrated.receipt_sha256,
    strategy:migrated.summary.strategy, display_name:'原版共振', source:'wtpy_callback', initial_capital_cny:'10000',
    funds:[{date:'20240103',closeprofit:'0',positionprofit:'0',dynbalance:'0',fee:'0'}],
    points:[['20240103','10000']], trades:{total:0,offset:0,items:[]},
    configuration:{start:202401030930,end:202401031500,porter_sha256:'c'.repeat(64)},
    provenance:{kind:'local_csv',adjustment:'none',history_start:null,history_end:null,fees_sha256:null,snapshot_sha256:null,parameters:{}},
    datasets:{positions:0,signals:0,closes:0,decisions:null},
  } satisfies WtpyReportV2)
  mount('/backtests?run='+legacy.run_id, client)
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
  expect(screen.getByLabelText('选择策略')).toHaveValue(strategyId)
  expect(screen.getAllByRole('option',{name:'共振原版'})).toHaveLength(1)
  fireEvent.change(screen.getByLabelText('选择历史回测'),{target:{value:migrated.run_id}})
  expect(await screen.findByRole('heading',{name:'wtpy 回测分析'})).toBeVisible()
  expect(screen.getByText(/原版共振.*本地 CSV/)).toBeVisible()
  expect(screen.getByLabelText('选择版本')).toHaveValue(strategyId+'@'+version)
  fireEvent.change(screen.getByLabelText('选择历史回测'),{target:{value:legacy.run_id}})
  expect(await screen.findByRole('heading',{name:'回测分析'})).toBeVisible()
})

test('同一策略同一区间以实际启动时间选中最新运行，未知时间排在最后', async () => {
  const recent = {...extra, started_at_local:'2026-12-08T09:30:00.200000'}
  const earlier = {...left, started_at_local:'2026-12-08T09:30:00.100000'}
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([right, earlier, recent]))
  mount()
  const list = await screen.findByRole('region',{name:'策略回测列表'})
  const rows = [...list.querySelectorAll<HTMLTableRowElement>('tbody tr')]
  expect(rows.map(row => row.cells[1].textContent)).toEqual([
    '2026-12-08 09:30:00.200000', '2026-12-08 09:30:00.100000', '未记录'])
  expect(rows[0].cells[2].textContent).toEqual(rows[1].cells[2].textContent)
  expect(rows[0].querySelector('input')).toBeChecked()
})

test('八 ETF 的原生报告只向目录明确登记的执行版本开放参数带入', async () => {
  const { WorkspaceAccess } = await import('./workspaceAccess')
  const alias = { id: 'resonance-regime-v1', version: '1.2.2' }
  const executable = { ...current, strategy_id: 'resonance_v1', strategy_version: 'resonance-regime-v1', archive_alias: alias }
  const native = { ...left, scope: api.WTPY_ARCHIVE_SCOPE, summary: summary('1.2.2') }
  const old = { ...right, scope: api.WTPY_ARCHIVE_SCOPE, summary: summary('1.2.1') }
  vi.mocked(catalog.fetchStrategyCatalog).mockResolvedValue([executable])
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([native, old]))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  const values = { capital: 123456, fee_reserve: 5.5, budget_fraction: .7 }
  client.setQueryData(['wtpy-backtest', native.run_id, native.receipt_sha256, 0], {
    schema: 'guanheng.wtpy-backtest-view.v2', run_id: native.run_id, receipt_sha256: native.receipt_sha256,
    strategy: alias, display_name: '八 ETF 共振', source: 'qmt_proxy', initial_capital_cny: '123456',
    funds: [{ date: '20240103', closeprofit: '0', positionprofit: '0', dynbalance: '0', fee: '0' }],
    points: [['20240103', '123456']], trades: { total: 0, offset: 0, items: [] },
    configuration: { start: 202401030930, end: 202401031500, porter_sha256: 'c'.repeat(64) },
    provenance: { kind: 'qmt_terminal', adjustment: 'front_ratio', history_start: null, history_end: null,
      fees_sha256: null, snapshot_sha256: null, parameters: values },
    datasets: { positions: 0, signals: 0, closes: 3, decisions: null },
    outcomes: [
      { side: 'ALL', wins: 1, losses: 1, flat: 1, gross: '1.01' },
      { side: 'LONG', wins: 1, losses: 0, flat: 0, gross: '2' },
      { side: 'SHORT', wins: 0, losses: 1, flat: 1, gross: '-0.99' },
    ],
  } satisfies WtpyReportV2)
  const ability = { enabled: true, reason: null }
  const carry = vi.fn()
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/backtests?run=' + native.run_id]}>
    <WorkspaceAccess.Provider value={{ directAccount: false, accountGeneration: 0, setOnlineResearch: carry,
      permissions: { account: ability, strategy: ability, watchlist: ability, backtest: ability } }}>
      <BacktestWorkspace />
    </WorkspaceAccess.Provider>
  </MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole('button', { name: '按本次参数再跑' })).toBeVisible()
  expect(screen.getByLabelText('平仓分析')).toHaveTextContent('33.33%')
  expect(screen.getByLabelText('选择版本')).toHaveValue('resonance_v1@resonance-regime-v1')
  expect(screen.getByLabelText('选择历史回测').querySelectorAll('option')).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: '带入在线预览' }))
  expect(carry).toHaveBeenCalledWith(expect.objectContaining({ strategy: 'resonance_v1@resonance-regime-v1', values }))
  fireEvent.change(screen.getByLabelText('选择策略'), { target: { value: 'resonance-regime-v1' } })
  expect(screen.getByLabelText('选择版本')).toHaveValue('resonance-regime-v1@1.2.1')
  expect(screen.getByRole('button', { name: '新建回测' })).toBeDisabled()
})

test('无本金的原生结果直接列出净盈亏与费用，不推测回报率', async () => {
  const entry = { ...left, scope: api.WTPY_ARCHIVE_SCOPE, summary: { ...left.summary,
    initial_capital_cny: null, net_pnl_cny: '-112.345', fees_cny: '6.75', trade_count: 23 } }
  vi.mocked(api.fetchBacktestArchiveSummaries).mockResolvedValue(index([entry]))
  mount()
  expect(await screen.findByText('-112.35')).toBeVisible()
  expect(screen.getByText('6.75')).toBeVisible()
  expect(screen.getByText('23')).toBeVisible()
  expect(screen.queryByText('总收益')).toBeNull()
})
