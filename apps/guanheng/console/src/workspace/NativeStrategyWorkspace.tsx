import StrategyLaunch, { carry, singleBacktest, standalone } from './StrategyLaunch'
import { Suspense, lazy, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import WtMonitor from './WtMonitor'

const StrategyAllocationPanel = lazy(() => import('./StrategyAllocationPanel'))
import { StrategyGroups, useStrategyGroups } from './StrategyGroups'
import { GroupControl, request, type ControlAccess } from './WtRunControls'
import { Link, useSearchParams } from 'react-router-dom'
import { fetchReadJson } from '../api'
import { useOperationsStatus } from './useOperationsStatus'
import { StrategyPicker, strategyKey, useStrategySelection } from './StrategyPicker'
import { useBacktestArchiveSummaries } from './useBacktestReports'
import { absoluteChinaTime } from '../components/RelativeTime'
import { runEvidence, runLabel, tradeChannelLabel } from './currentRun'
import './portfolio-surfaces.css'

type StrategyTrade = {
  code: string // 原版 WT 的合约代码。
  time: number // 上海时间 YYYYMMDDHHMM。
  direction: string // WT 多空方向。
  offset: string // WT 开平标签。
  price: number // 原版策略成交价。
  volume: number // 原版策略成交数量。
  fee: number // 原版策略记录的费用。
}

export default function NativeStrategyWorkspace({ tradesOnly = false }: { tradesOnly?: boolean }) {
  return tradesOnly ? <StrategyRecords tradesOnly /> : <NativeStrategyPage />
}

function NativeStrategyPage() {
  const operations = useOperationsStatus()
  const [params, setParams] = useSearchParams()
  const groupId = params.get('monitor_group') ?? ''
  const [definitionVersion, setDefinitionVersion] = useState(0)
  const [engineOpen, setEngineOpen] = useState(false)
  const control = useQuery({ queryKey: groupId ? ['strategy-control', groupId] : ['strategy-control'],
    queryFn: ({ signal }) => request<ControlAccess>('strategy-control' + (groupId ? '?group_id=' + encodeURIComponent(groupId) : ''), 'GET', undefined, signal),
    retry: false })
  const currentRun = groupId ? control.data?.current_run : operations.isError ? undefined : operations.data?.current_run
  const monitor = operations.data?.native_wt_monitor
  const archive = useBacktestArchiveSummaries()
  const directory = useStrategyGroups()
  const registered = groupId && directory.isSuccess && directory.data.groups?.[groupId]?.strategy
  const choice = registered && control.isSuccess && control.data.group_id === groupId && Array.isArray(control.data.strategies)
    ? control.data.strategies.find(item => item.id === registered && typeof item.strategy_version === 'string') : undefined
  const defaultStrategy = choice ? strategyKey({ strategy_id: choice.id, strategy_version: choice.strategy_version ?? null }) : undefined
  const selection = useStrategySelection(archive.data?.runs, false, defaultStrategy)
  const selected = selection.selected
  const settings = currentRun?.settings ?? (!groupId && currentRun === undefined && monitor?.state === 'available' ? monitor.run_settings : undefined)
  const report = currentRun?.report
  const activeStrategyId = currentRun?.strategy_id ?? selected?.strategy_id ?? ''
  const controlChoice = control.data?.strategies?.find(item => item.id === activeStrategyId)
  const paramsMap = currentRun?.settings?.parameters ?? {}
  const isAllocation =
    controlChoice?.position_policy === 'allocation' ||
    controlChoice?.position_policy === 'paper_allocation' ||
    Number(paramsMap.initial_cash ?? 0) > 0 ||
    Number(paramsMap.allocation_cash ?? 0) > 0
  const effectiveGroupId = groupId || control.data?.group_id || currentRun?.group_id || ''
  const isActiveRun = Boolean(currentRun && !['unregistered', 'stopped'].includes(currentRun.state))
  const autoOpenOps = Boolean(currentRun?.last_error) || (!isAllocation && !isActiveRun)
  const monitorView = (
    <WtMonitor key={'monitor:' + groupId} initialGroup={groupId}
      runId={currentRun?.run_id ?? undefined} bound={groupId || (monitor?.state === 'available' ? monitor.group_id : undefined)} />
  )
  const opsDrawer = (
    <details className="surface-card run-summary wt-engine-fold strategy-ops-fold" {...(autoOpenOps ? { open: true } : {})}>
      <summary className="strategy-ops-summary">
        <span>运行控制与组合管理</span>
        <span className="strategy-ops-pills">
          {effectiveGroupId ? <span className="alloc-pill">组合：{effectiveGroupId}</span> : null}
          <span className="alloc-pill">{runLabel(currentRun)}</span>
          {isActiveRun && report ? <span className="alloc-pill">通道：{tradeChannelLabel(report)}</span> : null}
        </span>
      </summary>
      <div className="strategy-ops-body">
        <StrategyGroups directory={directory} selected={groupId} primary={control.data?.group_id && !groupId ? control.data.group_id : operations.data?.current_run?.group_id}
          enabled={!!control.data?.enabled} strategies={control.data?.strategies ?? []} onDefinitionChange={() => setDefinitionVersion(version => version + 1)}
          choose={(id, strategy) => {
            const next = new URLSearchParams(params)
            if (id) next.set('monitor_group', id)
            else next.delete('monitor_group')
            if (strategy && strategy !== selected?.strategy_id) {
              next.delete('strategy')
              next.delete('run'); next.delete('compare'); next.delete('job')
            }
            setParams(next)
            void operations.refetch()
          }} />
        <GroupControl key={'control:' + groupId} groupId={groupId} group={monitor?.state === 'available' ? monitor.group_id : undefined}
          currentRun={currentRun} selectedStrategy={selected} definitionVersion={definitionVersion} refresh={() => { void operations.refetch() }} />
        {isActiveRun ? <section className="surface-card run-summary strategy-telemetry-card" aria-label="本次运行证据">
          <h2>本次运行</h2>
          <dl className="run-summary-values">
            <div><dt>初始化</dt><dd>{runEvidence(report?.initialization)}</dd></div>
            <div><dt>最近行情</dt><dd>{report?.last_market_at ? absoluteChinaTime(report.last_market_at) : runEvidence(report?.market)}</dd></div>
            <div><dt>最近决策</dt><dd>{report?.last_decision_at ? absoluteChinaTime(report.last_decision_at) : runEvidence(report?.decision)}</dd></div>
            <div><dt>交易通道</dt><dd>{tradeChannelLabel(report)}</dd></div>
            <div><dt>最近心跳</dt><dd>{report?.heartbeat_at || currentRun?.last_report_at ? absoluteChinaTime((report?.heartbeat_at ?? currentRun?.last_report_at)!) : '待核实'}</dd></div>
          </dl>
          {currentRun?.run_id ? <p className="strategy-run-id-line">运行编号 <code>{currentRun.run_id}</code>{' '}
            <Link to={'/orders?' + new URLSearchParams({ run: currentRun.run_id })}>核对本次运行记录 →</Link></p> : null}
        </section> : null}
        {settings && (!isActiveRun || !currentRun?.settings) ? <details className="surface-card run-summary"><summary>本次实际参数</summary>
          <p>{currentRun?.strategy_id ?? ('strategy' in settings ? String(settings.strategy) : '')} {currentRun?.strategy_version ?? ''} · {settings.entry}</p>
          {currentRun?.run_id ? <p>运行编号 {currentRun.run_id}{currentRun.observed_at ? ` · ${absoluteChinaTime(currentRun.observed_at)}` : ''}
            {' '}<Link to={'/orders?' + new URLSearchParams({ run: currentRun.run_id })}>核对本次运行记录</Link></p> : null}
          <p>交易标的 {settings.instruments.join('、')} · 业绩基准 {settings.benchmarks.join('、') || '无'}</p>
          <dl className="run-summary-values">{Object.entries(settings.parameters).map(([key, value]) =>
            <div key={key}><dt>{key}</dt><dd>{String(value)}</dd></div>)}</dl>
        </details> : null}
      </div>
    </details>
  )
  const runDraft = currentRun?.settings && currentRun.strategy_id && currentRun.strategy_version
    ? carry({ ...currentRun.settings, strategy: currentRun.strategy_id, strategy_version: currentRun.strategy_version }) : undefined
  const backtestDraft = runDraft && singleBacktest(directory.data?.groups[runDraft.group_id || effectiveGroupId], controlChoice?.engine)
    ? standalone(runDraft) : runDraft
  const destination = runDraft && new URLSearchParams({ strategy: runDraft.strategy + '@' + runDraft.version,
    ...(currentRun?.run_id ? { source_run: currentRun.run_id } : {}),
    ...(effectiveGroupId ? { monitor_group: effectiveGroupId } : {}) })
  return <section className="workspace-page strategy-catalog-workspace">
    <header className="strategy-page-heading"><h1>策略</h1><div className="strategy-page-controls">
      <StrategyPicker selection={selection} archivePending={archive.isPending} />
      {selected ? <Link className="strategy-backtest-link" to={'/backtests?' + new URLSearchParams({ strategy: strategyKey(selected) })}>查看该策略回测 →</Link> : null}
    </div></header>
    <StrategyLaunch mode="online" />
    <div className="run-actions">
      <Link to={'/strategy-management?' + (destination ?? params)} state={{ draft: runDraft }}>返回策略配置</Link>
      {runDraft && <Link to={'/backtests?' + destination + '&launch=1'} state={{ draft: backtestDraft }}>用本次参数回测</Link>}
    </div>
    {isAllocation ? (
      <>
        <Suspense fallback={<section className="surface-card live-strategy-panel" role="status">正在加载分账账本视图…</section>}>
          <StrategyAllocationPanel groupId={effectiveGroupId} strategyId={activeStrategyId} />
        </Suspense>
        {opsDrawer}
        <details className="surface-card run-summary wt-engine-fold" onToggle={event => setEngineOpen(event.currentTarget.open)}>
          <summary>WT 原生引擎监控与运行日志</summary>
          {engineOpen ? monitorView : null}
        </details>
      </>
    ) : isActiveRun ? (
      <>
        {monitorView}
        {opsDrawer}
      </>
    ) : (
      <>
        {opsDrawer}
        {monitorView}
      </>
    )}
  </section>
}

function StrategyRecords({ tradesOnly = false }: { tradesOnly?: boolean }) {
  const [selection, setSelection] = useState('')
  const operations = useOperationsStatus()
  const monitor = operations.data?.native_wt_monitor
  const names = monitor?.state === 'available' ? monitor.strategies : []
  const strategy = names.includes(selection) ? selection : names[0]
  const trades = useQuery({ queryKey: ['native-wt-trades', strategy], enabled: Boolean(strategy), retry: false,
    queryFn: ({ signal }) => fetchReadJson<{trades: StrategyTrade[]}>(
      '/v1/ui/native-wt/strategy-trades?' + new URLSearchParams({ strategy_id: strategy }), 'WT 策略成交', signal) })
  function refresh() {
    void operations.refetch()
    if (strategy) void trades.refetch()
  }
  return <section className={tradesOnly ? 'workspace-page' : 'surface-card run-summary'}>
    <header className="page-heading">
      {tradesOnly ? <h1>WT 策略成交</h1> : <h2>WT 策略成交</h2>}
      <button onClick={refresh}>刷新</button>
    </header>
    {operations.isPending ? <p role="status">正在读取原版 WT…</p> : null}
    {operations.isError || monitor?.state === 'unavailable' ? <p role="alert">原版 WT 监控暂不可用。</p> : null}
    {monitor?.state === 'available' ? <>
      <p>{monitor.group_id} · {monitor.running === null ? '进程未监测' : monitor.running ? '策略组运行中' : '策略组已停止'}</p>
      {names.length === 0 ? <p>当前策略组暂无策略记录。</p> : null}
    </> : null}
    {strategy ? <>
      <label>WT 成交来源 <select value={strategy} onChange={event => setSelection(event.target.value)}>
        {names.map(name => <option key={name} value={name}>{name}</option>)}
      </select></label>
      {trades.isError ? <p role="alert">WT 策略成交暂不可用。</p> : null}
      {trades.isPending ? <p role="status">正在读取策略成交…</p> : null}
      {trades.data ? trades.data.trades.length ?
        <div className="reader-table-scroll"><table className="reader-table">
          <thead><tr><th>时间（上海）</th><th>证券</th><th>方向</th><th>开平</th><th>价格</th><th>数量</th><th>费用</th></tr></thead>
          <tbody>{trades.data.trades.map((row, index) => {
            const stamp = String(row.time)
            return <tr key={row.code + ":" + stamp + ":" + index}>
              <td>{stamp.slice(0,4)}-{stamp.slice(4,6)}-{stamp.slice(6,8)} {stamp.slice(8,10)}:{stamp.slice(10,12)}</td>
              <td>{row.code}</td><td>{row.direction}</td><td>{row.offset}</td><td>{row.price}</td><td>{row.volume}</td><td>{row.fee}</td>
            </tr>
          })}</tbody>
        </table></div> : <p>当前策略暂无成交记录。</p> : null}
    </> : null}
  </section>
}
