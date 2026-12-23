import StrategyLaunch from './StrategyLaunch'
import { Component, lazy, Suspense, useState, type ReactNode } from 'react'
import { useNavigate, useSearchParams, Link } from 'react-router-dom'
import { WTPY_ARCHIVE_SCOPE } from './backtestApi'
import { useBacktestArchiveSummaries } from './useBacktestReports'
import { reportKey, reportLabel } from './backtestPresentation'
import { BacktestLauncher } from './WtRunControls'
import BacktestShelf from './BacktestShelf'
import BacktestSourceState from './BacktestSourceState'
import { StrategyPicker, strategyKey, useStrategySelection } from './StrategyPicker'
import BacktestReportList, { type ReportItem } from './BacktestReportList'
import { useWorkspaceAccess, type ResearchParameters } from './workspaceAccess'
import './backtest-performance.css'

// 完整分析及图表只随已选中的报告加载，列表共享的文字格式保持轻量。
const WtpyArchiveReport = lazy(() => import('./WtpyArchiveReport'))
const BacktestPerformance = lazy(() => import('./BacktestPerformance'))

/** 只隔离当前分析视图；归档目录与返回入口继续由外层工作区提供。 */
class BacktestAnalysisBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    if (this.state.failed) return <div>
      <p role="alert">回测分析页面加载失败。请检查连接后重新加载报告，或返回回测列表。</p>
      {/* 新document重建lazy与ESM加载状态，重新发起失败的分块请求；保留当前报告URL。 */}
      <button onClick={() => window.location.reload()}>重新加载报告</button>
    </div>
    return this.props.children
  }
}

/** 轻量归属目录先提供可选择列表，完整绩效只由主/对比选择读取。 */
export default function BacktestWorkspace() {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const { permissions, setOnlineResearch } = useWorkspaceAccess()
  const [replay, setReplay] = useState<ResearchParameters>()
  const runId = params.get('run')
  const query = useBacktestArchiveSummaries()
  const entries = [...(query.data?.runs ?? [])].sort((a, b) =>
    (b.started_at_local ?? '').localeCompare(a.started_at_local ?? '')
    || b.configuration.end - a.configuration.end || a.run_id.localeCompare(b.run_id))
  const selection = useStrategySelection(entries, true)
  const strategy = selection.selected
  const reports: ReportItem[] = entries.flatMap(entry => {
    const summary = entry.summary
    return summary && strategy && selection.archiveKey(entry) === strategyKey(strategy) ? [{ entry, summary }] : []
  })
  const unclassified = entries.filter(item => item.summary === null).length
  const selected = reports.find(item => item.entry.run_id === runId)
  const compareId = params.get('compare')
  const comparison = reports.find(item => item.entry.run_id === compareId && item !== selected
    && (item.entry.scope === WTPY_ARCHIVE_SCOPE) === (selected?.entry.scope === WTPY_ARCHIVE_SCOPE))
  const capitals = Object.fromEntries(reports.flatMap(item => item.summary.initial_capital_cny === null ? [] : [[reportKey(item.entry), item.summary.initial_capital_cny] as const]))
  function open(run: string, compare?: string) {
    if (!strategy) return
    const next = new URLSearchParams(params); next.set('strategy', strategyKey(strategy)); next.set('run', run); next.delete('job')
    if (compare && compare !== run) next.set('compare', compare); else next.delete('compare')
    setParams(next)
  }
  function back(nextReplay?: ResearchParameters) {
    setReplay(nextReplay)
    const next = new URLSearchParams(params); next.delete('run'); next.delete('compare')
    if (nextReplay) next.set('strategy', nextReplay.strategy)
    setParams(next)
  }
  function online(research: ResearchParameters) {
    setOnlineResearch?.(research)
    navigate('/strategies?' + new URLSearchParams({ strategy: research.strategy }))
  }
  const mainSelector = selected && <label>主报告<select aria-label="选择历史回测" value={selected.entry.run_id} onChange={event => {
    const next = reports.find(item => item.entry.run_id === event.target.value)
    open(event.target.value, (next?.entry.scope === WTPY_ARCHIVE_SCOPE) === (comparison?.entry.scope === WTPY_ARCHIVE_SCOPE) ? comparison?.entry.run_id : undefined)
  }}>
    {reports.map((item, index) => <option key={item.entry.run_id} value={item.entry.run_id}>{reportLabel(item.entry, item.summary.initial_capital_cny, index + 1)}</option>)}
  </select></label>
  return <section className="workspace-page bt-workspace">
    <header className="strategy-page-heading">{runId ? null : <h1>回测记录</h1>}
      <div className="strategy-page-controls">
        <StrategyPicker selection={selection} archivePending={query.isPending} />
        {strategy ? <div className="strategy-page-actions">
          {runId ? <button className="bt-back-list" onClick={() => back()}>← 返回回测列表</button> : null}
          {!runId ? <button disabled={query.isFetching} onClick={() => void query.refetch()}>刷新列表</button> : null}
          <Link className="strategy-backtest-link" to={'/strategies?' + new URLSearchParams({ strategy: strategyKey(strategy) })}>查看策略 →</Link>
        </div> : null}
      </div>
    </header>
    {!runId && <StrategyLaunch mode="backtest" />}
    {!runId && <BacktestLauncher key={replay?.report ?? 'new'} selectedStrategy={strategy} research={replay} onClearResearch={() => setReplay(undefined)} />}
    {!runId && !params.has('job') && permissions?.backtest.enabled && <BacktestShelf entries={entries} />}
      {query.isPending ? <p role="status">正在读取回测记录…</p> : null}
      {query.isError ? <><p role="alert">报告目录读取失败。{query.data ? '保留上次目录及读取时间。' : ''}</p><BacktestSourceState /><button onClick={() => void query.refetch()}>刷新历史报告</button></> : null}
      {query.data?.invalid_receipts ? <p role="alert">{query.data.invalid_receipts} 份报告未通过校验，请核查原件。</p> : null}
      {query.data?.unarchived_runs ? <p role="status">{query.data.unarchived_runs} 项运行尚未保存完成证明。</p> : null}
      {unclassified ? <p role="alert">{unclassified} 份报告的归属读取失败，其他报告仍可查看。<button disabled={query.isFetching} onClick={() => void query.refetch()}>重读报告目录</button></p> : null}
    {strategy ? <>
      {runId ? <>
        {selected && compareId && !comparison ? <p role="status">当前策略下未取得该对比报告，请重新选择。<button onClick={() => open(runId)}>重新选择对比报告</button></p> : selected ? <BacktestAnalysisBoundary key={strategyKey(strategy) + selected.entry.run_id + selected.entry.receipt_sha256 + (compareId ?? '')}><Suspense fallback={<p role="status">正在读取所选报告…</p>}>{selected.entry.scope === WTPY_ARCHIVE_SCOPE
          ? <WtpyArchiveReport entry={selected.entry} comparison={comparison?.entry} mainSelector={mainSelector}
            researchStrategy={!strategy.historyOnly ? strategyKey(strategy) : undefined}
            onReplay={permissions?.backtest.enabled ? back : undefined} onOnline={permissions?.strategy.enabled ? online : undefined} />
          : <BacktestPerformance entry={selected.entry} entries={reports.filter(item => item.entry.scope !== WTPY_ARCHIVE_SCOPE).map(item => item.entry)}
              capitalLabels={capitals} initialComparison={compareId ?? ''} onRefreshArchive={() => void query.refetch()}
              archiveRefreshing={query.isFetching} mainSelector={mainSelector} />}</Suspense></BacktestAnalysisBoundary> : <p role="status">{query.isPending ? '正在读取所选报告…' : '当前策略下未取得该报告，请返回列表重新选择。'}</p>}
      </> : query.data ? <BacktestReportList key={strategyKey(strategy)} reports={reports} pending={false} unclassified={unclassified} onOpen={open} /> : null}
    </> : null}
  </section>
}
