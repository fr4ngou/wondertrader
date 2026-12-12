import { WorkspaceDock } from './WorkspaceDock'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { absoluteChinaTime } from '../components/RelativeTime'
import { useOperationsStatus } from './useOperationsStatus'
import { runLabel } from './currentRun'
import { isTradingDay, useWorkspaceAccess } from './workspaceAccess'
import { fetchReadJson } from '../api'
import { type ExecutionControl, type RuntimeIssue } from './wtRuntimeApi'
import { fetchWtInstances, type WtInstance, type WtInstances } from './wtInstancesApi'
import './operations.css'
import { StatusBadge } from './StatusBadge'

const time = (value: string | null) => value ? absoluteChinaTime(value) : '未知'
const support = (value: boolean | null) => value === null ? '未知' : value ? '支持' : '未声明支持'
const queryLabels = { unconfigured: '未配置', responding: '本次可响应', unavailable: '不可用' }
const healthLabels = { ready: '已就绪', degraded: '诊断降级', faulted: '不可用', unavailable: '读取失败' }
const issueLabels = {first_reported: '首先报告的问题', also_reported: '同时报告的问题', unattributed: '问题说明'}
type ArchiveStatus = {
  enabled: boolean; status: 'disabled' | 'unknown' | 'complete' | 'partial'
  trading_day: string | null; missing_count: number | null
}

async function readArchiveStatus(signal: AbortSignal) {
  const result = await fetchReadJson<ArchiveStatus>('/v1/ui/archive/status', '归档覆盖', signal, 'status')
  if (!result || typeof result.enabled !== 'boolean' || !['disabled', 'unknown', 'complete', 'partial'].includes(result.status)
    || (result.trading_day !== null && !isTradingDay(result.trading_day))
    || (result.missing_count !== null && (!Number.isSafeInteger(result.missing_count) || result.missing_count < 0))) {
    throw new Error('归档覆盖暂无法核验')
  }
  return result
}

type InstancesReadView = {
  /** 当前轮只读DTO；失败行保持unavailable，不由缓存恢复为就绪。 */
  current: WtInstances
  /** 当前最多8行各自最后成功的完整发布；仅供失败时带原时间展示。 */
  successful: Record<string, WtInstance>
}

function IssueDetail({issue}: {issue?: RuntimeIssue | null}) {
  return issue ? <aside className="operations-issue" aria-label={issueLabels[issue.relation]}>
    <p><b>{issueLabels[issue.relation]}：</b>{issue.summary}</p>
    <p><b>影响：</b>{issue.impact}</p><p><b>处理：</b>{issue.action}</p>
  </aside> : null
}

/** 开关描述最近执行配置；刷新失败时当前值未知，历史值显式标注。 */
function orderSwitchText(control: ExecutionControl | null | undefined, stale: boolean, inactive: boolean) {
  const known = control?.state === 'available' && typeof control.writes_enabled === 'boolean'
  const label = control?.writes_enabled ? '开启' : '关闭'
  if (stale) return known ? `当前未知（上次配置：${label}）` : '当前未知'
  if (!known) return '未知'
  return inactive ? `最近配置为${label}` : label
}

export default function OperationsWorkspace() {
  const client = useQueryClient()
  const runtime = useQuery({queryKey:['independent-wt-instances'],queryFn:async({signal}):Promise<InstancesReadView>=>{
    const current = await fetchWtInstances(signal)
    const previous = client.getQueryData<InstancesReadView>(['independent-wt-instances'])?.successful
    const successful: Record<string, WtInstance> = {}
    for (const instance of current.instances) {
      const value = instance.state === 'available' ? instance : instance.state === 'unavailable' ? previous?.[instance.scope_id] : undefined
      if (value) successful[instance.scope_id] = value
    }
    return {current,successful}
  },
    retry:false,refetchInterval:15_000,refetchOnWindowFocus:false,refetchOnReconnect:false})
  const operations = useOperationsStatus()
  const { permissions } = useWorkspaceAccess()
  const archive = useQuery({ queryKey: ['archive-status'], queryFn: ({ signal }) => readArchiveStatus(signal),
    enabled: Boolean(permissions), retry: false, refetchInterval: 30_000 })
  const archiveState = archive.isError ? 'unknown' : archive.data?.status
  const currentRun = operations.isError ? undefined : operations.data?.current_run
  const data = runtime.data?.current; const query = operations.data?.query
  const native = operations.data?.native_wt_monitor
  const group = operations.data?.service_group
  const fetching = runtime.isFetching || operations.isFetching || archive.isFetching
  return <section className="workspace-page operations-workspace">
    <header className="page-heading"><h1>系统状态</h1><button disabled={fetching}
      onClick={() => void Promise.all([runtime.refetch(), operations.refetch(), ...(permissions ? [archive.refetch()] : [])])}>{fetching ? '正在读取…' : '重新读取状态'}</button></header>
    {!native && runtime.isError ? <p role="alert">WT运行状态读取失败。{data ? '当前保留上次成功结果和时间。' : '请稍后重新读取。'}</p> : null}
    {!native && data?.catalog_reason ? <p role="alert">{data.catalog_reason}</p> : null}
    <WorkspaceDock layoutId="operations" primaryTitle="WT 运行实例" secondaryTitle="行情查询服务"
      primary={native ? <section className="surface-card runtime-instance" aria-label="原版 WT 策略组">
        <header><div><h2>原版 WT 策略组</h2>
          <StatusBadge state={currentRun?.state ?? (!operations.isError && native.state === 'available' && native.running ? 'ready' : 'unavailable')}
            label={currentRun ? runLabel(currentRun) : operations.isError || native.state === 'unavailable' ? '读取失败' : native.running === null ? '未监测' : native.running ? '运行中' : '已停止'} />
        </div><time>{time(operations.data!.observed_at)}</time></header>
        {!operations.isError && native.state === 'available' ? <ul className="runtime-component-list">
          <li><span>策略组</span><strong>{native.group_id}</strong></li>
          <li><span>策略</span><strong>{native.strategies.join('、') || '暂无发布'}</strong></li>
          <li><span>已登记交易通道</span><strong>{native.channels.join('、') || '暂无发布'}</strong></li>
        </ul> : <p role="alert">无法读取 WtMonSvr 策略组状态。</p>}
      </section> : <>{group ? <section className="surface-card runtime-instance" aria-label="WT 服务组健康">
        <header><div><h2>WT 服务组健康</h2><StatusBadge state={operations.isError ? 'unavailable' : group.state}
          label={operations.isError ? '当前未知' : healthLabels[group.state]} /></div><time>{time(operations.data!.observed_at)}</time></header>
        {operations.isError ? <p role="alert">本轮读取失败，当前服务健康未知。</p> : <>
          {group.state === 'unavailable' && <p role="alert">无法核实完整服务组，请核对只读实例清单。</p>}
          {group.services.length > 0 && <><p>{group.counts.total} 个服务，{group.counts.faulted} 个不可用，{group.counts.degraded} 个诊断降级</p>
            <ul className="runtime-component-list">{group.services.map(service => <li key={service.name}>
              <div>{service.name}{service.issues.map(i => <small key={i.code}>{i.label}</small>)}
                {service.components.flatMap((c, index) => c.issues.map(i =>
                  <small key={index + i.code}>{c.name} · {i.label}</small>))}</div>
              <StatusBadge state={service.state} label={healthLabels[service.state]} />
            </li>)}</ul></>}</>}
      </section> : null}{data?.instances.map(instance => {
      const retained = instance.state === 'unavailable' ? runtime.data?.successful[instance.scope_id] : undefined
      const published = instance.runtime ?? retained?.runtime
      return <section key={instance.scope_id} className="surface-card runtime-instance" aria-label={`${instance.label}运行状态`}>
      <header><div><h2>{instance.label}</h2><StatusBadge state={instance.runtime?.state ?? instance.state}
        label={instance.runtime?.label ?? (instance.state === 'unavailable' ? '读取失败' : '未配置')} /></div><time>{time(instance.published_at ?? retained?.published_at ?? null)}</time></header>
      {instance.state === 'unavailable' ? <p role="alert">{instance.reason}{retained ? '以下保留上次成功结果和原发布时间；当前运行状态未知。' : ''}</p> : null}
      {published ? <><ul className="runtime-component-list">{published.components.map(item => <li key={item.name}>
        <div>{item.display_name}{item.data?.basis_date ? <small>数据交易日 {item.data.basis_date}</small> : null}
          {item.activity ? <small>活动订阅流 {item.activity.active_streams}</small> : null}
          {item.name === 'execution' ? <small className="execution-control">WT 下单开关：{orderSwitchText(item.execution_control,
            runtime.isError || instance.state === 'unavailable', published.state !== 'ready' || item.state !== 'ready')}</small> : null}</div>
        <StatusBadge state={item.state} label={item.label} />
        {item.issue || item.data || item.activity || item.name === 'execution' ? <details className="compact-details"><summary>查看详情</summary><IssueDetail issue={item.issue} />
          {item.activity ? (item.activity.reads.length ? <ul>{item.activity.reads.map(read =>
            <li key={read.operation}>{read.label}最近成功 · {time(read.at)}</li>)}</ul> : <p>本次启动后尚无成功的业务读取记录。</p>) : null}
          {item.data ? <p>{item.data.label}{item.data.ready === null ? ' · 数据状态未知' : item.data.ready ? ' · 保留最近发布数据' : ' · 尚未发布策略数据'}
            {item.data.published_at ? ` · ${time(item.data.published_at)}` : ''}</p> : null}
          {item.name === 'execution' ? <p>下单开关显示本代执行配置；实际委托由策略信号、账户权限和交易风控共同决定。</p> : null}</details> : null}
      </li>)}</ul><details className="compact-details"><summary>实例说明</summary><p>显示此WT实例最近发布的状态。</p>
        <p>本次读取：{time(data.observed_at)}</p><IssueDetail issue={published.issue} />
        <p>组件状态由WT发布，业务数据保留各自更新时间。</p></details></> : instance.state === 'unavailable' ? null : <p role="status">{instance.reason}</p>}
    </section>})}</>}
    secondary={<>{operations.isError ? <p role="alert">行情查询状态读取失败。{query ? '当前保留上次成功结果和时间。' : '请稍后重新读取。'}</p> : null}
    {query ? <section className="surface-card runtime-instance" aria-label="行情查询服务">
      <header><div><h2>行情查询服务</h2><StatusBadge state={query.state} label={queryLabels[query.state]} /></div>
        <time>{time(operations.data!.observed_at)}</time></header>
      <ul className="runtime-component-list"><li><span>历史查询</span><StatusBadge state={query.history_supported ? 'responding' : 'unknown'} label={support(query.history_supported)} /></li>
        <li><span>快照查询</span><StatusBadge state={query.snapshot_supported ? 'responding' : 'unknown'} label={support(query.snapshot_supported)} /></li></ul>
      <details className="compact-details"><summary>连接说明</summary><p>{query.reason}</p></details>
    </section> : null}
    {archive.data?.enabled || archive.isError ? <section className="surface-card runtime-instance" aria-label="本地行情归档">
      <header><div><h2>本地行情归档</h2><StatusBadge state={archiveState ?? 'unknown'}
        label={archiveState === 'complete' ? '归档完整' : archiveState === 'partial' ? '归档有缺口' : '覆盖待核实'} /></div>
        {archive.data?.trading_day ? <time dateTime={archive.data.trading_day}>{archive.data.trading_day}</time> : null}</header>
      {archiveState === 'partial' && archive.data?.missing_count != null ? <p>归档回执记录 {archive.data.missing_count} 项缺口。</p> : null}
      {archiveState === 'unknown' ? <p>等待可核验的归档回执。</p> : null}
    </section> : null}</>} />
  </section>
}
