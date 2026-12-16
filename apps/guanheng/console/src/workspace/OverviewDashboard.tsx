import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
import { absoluteChinaTime } from '../components/RelativeTime'
import { automaticUpdateLabel } from '../observation/presentation'
import { repairActive, useObservationUpdates } from '../observation/useObservationUpdates'
import { ArchiveProgress } from './ArchiveProgress'
import { taskStates, useBacktestTasks } from './backtestTasks'
import { executionModeNames, runEvidence, runLabel, runStateNames, tradeChannelLabel } from './currentRun'
import type { OperationsStatus } from './operationsApi'
import { StatusBadge } from './StatusBadge'
import { fetchRunningStrategies } from './strategyCatalogApi'
import { useArchiveStatus } from './useArchiveStatus'
import { useBacktestArchiveSummaries } from './useBacktestReports'
import { useOperationsStatus } from './useOperationsStatus'
import { useWorkspaceAccess } from './workspaceAccess'
import { WorkspaceDock } from './WorkspaceDock'
import './overview-dashboard.css'

const states: Record<string, string> = {
  ready: '就绪', responding: '查询可用', idle: '等待交易时段', stopped: '已停止', unknown: '待核实',
  unconfigured: '未配置', disabled: '未启用', waiting: '等待中', unreachable: '连接不可用',
  unavailable: '不可用', starting: '启动中', stopping: '停止中', degraded: '已降级',
  failed: '失败', faulted: '异常', backoff: '等待重试', circuit_open: '重试暂停', stop_timeout: '停止超时',
}
const faultStates = new Set(['unreachable', 'unavailable', 'degraded', 'failed', 'faulted', 'circuit_open', 'stop_timeout'])
const activeJobs = new Set(['accepted', 'running', 'publishing', 'cancelling'])
const archiveLink = '/operations'
const observationLink = '/observation/quality'

function ObservedTime({ at }: { at?: string | null }) {
  return at && Number.isFinite(Date.parse(at)) ? <time dateTime={at}>{absoluteChinaTime(at)}</time> : null
}

function Card({ title, to, link, children, className = '' }: {
  title: string; to: string; link: string; children: ReactNode; className?: string
}) {
  return <section className={`surface-card overview-panel ${className}`} aria-label={title}>
    <header><h2>{title}</h2><NavLink to={to}>{link} →</NavLink></header>
    {children}
  </section>
}

function StrategySummary({ managed, data, failed }: {
  managed: boolean; data?: OperationsStatus; failed: boolean
}) {
  const catalog = useQuery({ queryKey: ['overview-running-strategies'],
    queryFn: ({ signal }) => fetchRunningStrategies(signal), retry: false, refetchInterval: 15_000,
    enabled: !managed && !data?.native_wt_monitor })
  if (!managed && !data?.native_wt_monitor) return <Card title="在线策略" to="/strategies" link="查看策略" className="overview-running">
    {catalog.isError ? <p role="status">本轮运行状态读取失败。 <button onClick={() => void catalog.refetch()}>重新读取</button></p>
      : catalog.isPending ? <p role="status">正在读取运行状态…</p>
        : catalog.data === null ? <p role="status">当前运行状态待核实。</p>
          : !catalog.data.length ? <p role="status">当前没有运行中的策略。</p>
            : <ul>{catalog.data.map(row => {
              const key = `${row.strategy_id}@${row.strategy_version ?? 'unknown'}`
              return <li key={key}><NavLink to={'/strategies?' + new URLSearchParams({ strategy: key, view: 'runtime' })}>
                <strong>{row.display_name}{row.strategy_version && <small>v{row.strategy_version}</small>}</strong>
                <span>{row.status_label}</span>
              </NavLink></li>
            })}</ul>}
  </Card>

  const run = data?.current_run
  const monitor = data?.native_wt_monitor
  const native = monitor?.state === 'available' ? monitor : undefined
  const groups = [...(native?.portfolios ?? [])]
  const primaryId = run?.group_id ?? native?.group_id
  if (primaryId && !groups.some(group => group.id === primaryId)) {
    groups.push({ id: primaryId, name: primaryId, running: native?.group_id === primaryId ? native.running : null })
  }
  groups.sort((a, b) => Number(b.running === true) - Number(a.running === true))
  return <Card title="在线策略" to="/strategies" link="查看策略" className="overview-running">
    {groups.length === 0 && <p role="status">{failed ? '策略状态暂不可用' : run ? runLabel(run) : '策略组状态待核实'}</p>}
    {groups.length > 0 && <ul>{groups.map(({ id, name, running }) => {
      const current = run?.group_id === id ? run : undefined
      const report = current?.report
      const mode = current?.execution_mode ?? report?.execution_mode
      return <li key={id}>
        <NavLink to={'/strategies?' + new URLSearchParams({ monitor_group: id })}>
          <strong>{name}</strong><span>{current ? runStateNames[current.state] : running === true ? '运行中' : running === false ? '已停止' : '待核实'}</span>
        </NavLink>
        {current && <div className="overview-detail">
          {mode && <span>{executionModeNames[mode]}</span>}
          {current.strategy_id && !native?.strategies.includes(current.strategy_id) && <span>{current.strategy_id}</span>}
          {report && <span>行情 {runEvidence(report.market)} · 通道 {tradeChannelLabel(report)} · 决策 {runEvidence(report.decision)}
            {report.last_decision_at && <> · <ObservedTime at={report.last_decision_at} /></>}</span>}
          {current.last_report_at && <span>上报 <ObservedTime at={current.last_report_at} /></span>}
        </div>}
        {native?.group_id === id && (native.strategies.length > 0 || native.channels.length > 0) &&
          <div className="overview-detail">
            {native.strategies.length > 0 && <span>策略 {native.strategies.join('、')}</span>}
            {native.channels.length > 0 && <span>交易通道 {native.channels.join('、')}</span>}
          </div>}
      </li>
    })}</ul>}
    {groups.length > 0 && monitor?.state === 'unavailable' && <p className="overview-detail">WT 策略组监控暂不可用</p>}
  </Card>
}

function serviceRows(data?: OperationsStatus) {
  const managed = Boolean(data?.deployment)
  const service = data?.deployment?.services
  const gateway = data?.deployment?.gateways
  const native = data?.native_wt_monitor?.state
  const collection = data?.collection
  const collectionState = service?.collection?.state ?? (collection?.state !== 'unconfigured' ? collection?.state : undefined)
  return [
    ...(data ? [{ name: '行情查询', state: data.query.state, to: '/market', gateway: false }] : []),
    ...(managed ? [
      { name: 'Guanheng Server', state: service?.web?.state, to: '/management', gateway: false },
      { name: '业务 QMT Proxy', state: gateway?.business.state, to: '/management?tab=gateways', gateway: true },
      { name: '全推 QMT Proxy', state: gateway?.fullpush.state, to: '/management?tab=gateways', gateway: true },
      { name: '策略 QMT Proxy', state: gateway?.strategy.state, to: '/management?tab=gateways', gateway: true },
      { name: '市场观察采集', state: service?.observation?.state, to: '/management?tab=observation', gateway: false },
    ] : []),
    ...(managed || collectionState && collectionState !== 'disabled' ? [{ name: 'QuoteFactory', state: collectionState,
      to: managed ? '/management?tab=collection' : '/operations', gateway: false }] : []),
    ...(managed || native ? [{ name: 'WtMonSvr', state: service?.wt_monitor?.state ?? (native === 'available' ? 'responding' : native),
      to: managed ? '/management?tab=wt_monitor' : '/strategies', gateway: false }] : []),
    ...(data?.service_group?.services.map(({ name, state }) => ({ name, state, to: '/operations', gateway: false })) ?? []),
  ]
}

export type OrderAttention = { working: number; partial: number; rejected: number; unverified: boolean }

export function OverviewDashboard({ account, orders, observationAvailable }: {
  account: ReactNode; orders: OrderAttention; observationAvailable: boolean
}) {
  const { permissions } = useWorkspaceAccess()
  const operations = useOperationsStatus(Boolean(permissions))
  const archive = useArchiveStatus(Boolean(permissions), true)
  const observation = useObservationUpdates(observationAvailable)
  const backtests = useBacktestTasks('', permissions?.backtest.enabled === true, 30_000)
  const reports = useBacktestArchiveSummaries(Boolean(permissions), 60_000)
  const data = operations.isError ? undefined : operations.data
  const receipt = archive.isError ? undefined : archive.data
  const update = observation.isError ? undefined : observation.data
  const scheduled = update?.runs?.find(row => row.execution_mode === 'scheduled')
  const jobs = backtests.isError ? undefined : backtests.data
  const active = jobs?.filter(job => activeJobs.has(job.state)) ?? []
  const latestJob = jobs?.[0]
  const displayed = [...new Set([...active, ...(jobs?.slice(0, 5) ?? [])])].slice(0, 8)
  const recentReport = reports.isError ? undefined : reports.data?.runs.filter(entry => entry.summary).sort((a, b) =>
    (b.started_at_local ?? '').localeCompare(a.started_at_local ?? '') || b.configuration.end - a.configuration.end)[0]
  const rows = serviceRows(data)
  const faults = rows.filter(row => row.state && faultStates.has(row.state))
  const run = data?.current_run
  const evidenceNeedsAttention = [run?.report?.initialization, run?.report?.trade_channel].some(value => {
    const state = value && typeof value === 'object' && 'state' in value ? value.state : value
    return ['failed', 'lost', 'identity_changed', 'reduce_only', 'paused'].includes(String(state))
  })
  const archiveLabel = !receipt ? (archive.isPending ? '正在读取回执' : '归档状态暂不可用')
    : !receipt.enabled ? '未启用' : receipt.in_progress ? '正在归档'
      : receipt.status === 'complete' ? '归档完整' : receipt.status === 'partial' ? '归档有缺口' : '覆盖待核实'
  const orderAlerts = permissions?.account.enabled && (orders.unverified || orders.working > 0 || orders.rejected > 0)
  const strategyAlert = operations.isError || run?.state === 'unknown' || run?.target_conflict || evidenceNeedsAttention
  const archiveAlert = receipt?.enabled && (receipt.status === 'partial' || receipt.progress?.interrupted) && !receipt.in_progress
  const observationAlert = observationAvailable && (observation.isError || ['failed', 'partial'].includes(scheduled?.status ?? '')
    || ['stale', 'not_running_or_stale'].includes(update?.scheduler?.state ?? ''))
  const backtestAlert = latestJob && (latestJob.state === 'unknown' || (latestJob.state === 'failed'
    && Date.now() - Date.parse(latestJob.accepted_at ?? '') < 24 * 60 * 60 * 1000)) ? latestJob : undefined
  return <>
    {permissions && (orderAlerts || strategyAlert || faults.length > 0 || archiveAlert || observationAlert || backtestAlert) &&
      <section className="surface-card overview-risk" aria-label="待处理事项">
        <h2>待处理</h2>
        <ul>
          {orderAlerts && orders.working > 0 && <li><NavLink to="/orders?status=working">{orders.working} 笔在挂{orders.partial ? `，其中 ${orders.partial} 笔部分成交` : ''}</NavLink></li>}
          {orderAlerts && orders.rejected > 0 && <li><NavLink to="/orders?status=rejected">{orders.rejected} 笔拒单</NavLink></li>}
          {orderAlerts && orders.unverified && <li><NavLink to="/orders">账户在挂数量待核实</NavLink></li>}
          {strategyAlert && <li><NavLink to="/strategies">{run?.target_conflict ? '策略组运行目标冲突' : evidenceNeedsAttention ? '策略初始化或交易通道异常' : '在线策略状态待核实'}</NavLink></li>}
          {faults.map(({ name, state, to }) => <li key={`fault-${name}`}><NavLink to={to}>{name} · {states[state!]}</NavLink></li>)}
          {archiveAlert && <li><NavLink to={archiveLink}>{receipt.progress?.interrupted ? '行情归档中断' : '行情归档有缺口'}{receipt.missing_count == null ? '' :
            ` · ${receipt.first_gap_day ?? receipt.trading_day ?? ''} 起有 ${receipt.missing_count} 项待补或复核`}</NavLink></li>}
          {observationAlert && <li><NavLink to={observationLink}>市场观察数据更新待核对</NavLink></li>}
          {backtestAlert && <li><NavLink to={'/backtests?' + new URLSearchParams({ job: backtestAlert.key })}>最近回测 · {taskStates[backtestAlert.state]}</NavLink></li>}
        </ul>
      </section>}
    <WorkspaceDock layoutId="overview" primaryTitle="账户概况" secondaryTitle="在线策略" secondaryWidth={400}
      primary={account} secondary={<StrategySummary managed={Boolean(permissions && permissions.strategy.managed !== false)}
        data={data} failed={operations.isError} />} />
    {permissions && <div className="overview-panels">
      <Card title="系统与通道" to="/operations" link="查看系统状态" className="overview-systems">
        <dl className="overview-summary-rows">{rows.map(row => <div key={`${row.to}/${row.name}`}>
          <dt><NavLink to={row.to}>{row.name}</NavLink></dt>
          <dd><StatusBadge state={faultStates.has(row.state ?? '') ? 'degraded' : row.state ?? 'unknown'}
            label={row.gateway && row.state === 'waiting' ? '等待握手' : states[row.state ?? 'unknown'] ?? states.unknown} /></dd>
        </div>)}</dl>
        <div className="overview-detail">
          {data?.query.state === 'responding' && <span>行情能力 {[data.query.snapshot_supported && '快照', data.query.history_supported && '历史 K 线'].filter(Boolean).join('、') || '待核实'}</span>}
          {data?.telemetry.available && data.telemetry.received_at && <span>最近采集 <ObservedTime at={data.telemetry.received_at} /></span>}
          {data?.deployment?.gateway_observed_at && <span>通道检查 <ObservedTime at={data.deployment.gateway_observed_at} /></span>}
        </div>
        {operations.isError && <p role="status">本轮系统状态读取失败</p>}
      </Card>
      <Card title="行情归档" to={data?.deployment ? '/management?tab=collection' : archiveLink}
        link={data?.deployment ? '查看归档回执' : '查看归档状态'}>
        <p>{archiveLabel}{receipt?.trading_day && !receipt.progress && ` · ${receipt.trading_day}`}</p>
        {receipt?.progress ? <ArchiveProgress progress={receipt.progress} />
          : archiveAlert && receipt.missing_count != null && <p className="overview-detail">{receipt.missing_count} 项待补或复核</p>}
      </Card>
      <Card title="市场观察" to={observationLink} link="查看更新与缺口">
        <p>{!observationAvailable ? '数据源不可用' : observation.isPending ? '正在检查更新状态…'
          : automaticUpdateLabel(update?.scheduler, scheduled?.status)}</p>
        <div className="overview-detail">
          {scheduled && <span>最近定时更新 <ObservedTime at={scheduled.completed_at} /></span>}
          {repairActive(update?.data_repair) && <span>数据缺口正在补齐</span>}
        </div>
      </Card>
      <Card title="回测任务" to="/backtests" link="查看回测">
        {!permissions.backtest.enabled ? <p>回测任务未启用</p> : !jobs ? <p>{backtests.isError ? '回测状态暂不可用' : '正在读取任务…'}</p>
          : !jobs.length ? <p>暂无回测任务</p> : <>
            <p>{active.length ? `${active.length} 项进行中` : '当前无进行中的任务'}</p>
            <ul className="overview-task-list">{displayed.map(job => <li key={job.key}>
              <NavLink to={'/backtests?' + new URLSearchParams({ job: job.key, ...(job.strategy && job.strategy_version
                ? { strategy: `${job.strategy}@${job.strategy_version}` } : {}) })}>
                <span>{job.strategy ?? '回测任务'} <small><ObservedTime at={job.accepted_at} /></small></span>
                <span>{taskStates[job.state]}</span>
              </NavLink>
            </li>)}</ul>
          </>}
        {recentReport ? <p className="overview-detail"><NavLink to={'/backtests?' + new URLSearchParams({ run: recentReport.run_id })}>
          最近归档报告 · {recentReport.configuration.label || recentReport.configuration.name}</NavLink></p>
          : reports.isError && <p role="status" className="overview-detail">回测报告目录暂不可用</p>}
      </Card>
    </div>}
  </>
}
