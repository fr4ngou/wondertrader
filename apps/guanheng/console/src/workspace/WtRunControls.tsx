import { AllocationPreviewSection, collectInventoryQuantities, type AllocationPreview } from './AllocationPreviewSection'
import { consoleFetch } from '../sessionApi'
import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { absoluteChinaTime } from '../components/RelativeTime'
import { executionModeNames, runLabel, type CurrentRun, type ExecutionMode } from './currentRun'
import { strategyKey } from './StrategyPicker'
import type { StrategyDefinition } from './strategyCatalogApi'
import { useWorkspaceAccess, type ResearchParameters } from './workspaceAccess'
import { ReplayProgress } from './ReplayProgress'
import { taskStates, useBacktestTasks, type Job, type JobState } from './backtestTasks'
import './run-controls.css'

/** 当前运行模式可见的清单字段。 */
type Field = {
  /** 表单名称。 */ label: string
  /** 输入值类型。 */ type: 'integer' | 'number' | 'boolean' | 'string'
  /** 清单默认值。 */ default: string | number | boolean
  /** 可由操作者覆盖。 */ editable?: boolean
  /** 下界。 */ min?: number
  /** 上界。 */ max?: number
  /** 可选值。 */ options?: (string | number)[]
  /** 缺省为两种模式共用。 */ modes?: ('online' | 'backtest')[]
}

export type DeploymentTarget = {
  enable_execution?: boolean
  execution_mode?: ExecutionMode | null
  trade_route?: string | null
  binding_id?: string | null
  account_environment?: string | null
  deployment_digest?: string | null
}

export type Choice = {
  runtime?: 'wtpy' | 'wtgo' | 'python' | 'unknown'
  multi_instance?: boolean
  read_only?: boolean
  position_policy?: string
  id: string
  strategy_version?: string | null
  name: string
  unavailable: string | null
  engine?: string
  entry?: string
  entrypoint?: string
  start?: string
  end?: string
  instruments?: string[]
  benchmarks?: string[]
  fixed_instruments?: boolean
  parameters?: Record<string, Field>
  deployment_target?: DeploymentTarget | null
}

function savedValue(field: Field, saved: unknown) {
  if (field.editable === false) return undefined
  if (field.options?.length && !field.options.includes(saved as never)) return undefined
  if (field.type === 'string' || field.type === 'boolean') return typeof saved === field.type ? saved : undefined
  if (typeof saved !== 'number' || !Number.isFinite(saved) || (field.type === 'integer' && !Number.isInteger(saved))
    || (field.min !== undefined && saved < field.min) || (field.max !== undefined && saved > field.max)) return undefined
  return saved
}

function backtestValue(key: string, value: unknown) {
  if (value == null) return '未记录'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (key === 'period' && typeof value === 'string') {
    const match = /^([md])(\d+)$/.exec(value)
    if (match) return `${match[2]} ${match[1] === 'm' ? '分钟' : '天'}`
  }
  if (key === 'barCnt' && typeof value === 'number') return `${value} 根`
  return String(value)
}

export function runtimeTag(runtime?: string | null): 'wtgo' | 'wtpy' | 'unknown' {
  if (runtime === 'wtgo') return 'wtgo'
  if (runtime === 'unknown') return 'unknown'
  return 'wtpy'
}

/** 清单字段在配置、在线和回测间共用；回测条件仅用于主表单。 */
export function RunFields({ item, backtest = false, research, draft }: {
  /** 当前模式清单。 */ item: Choice
  /** 是否展示日期与模拟滑点。 */ backtest?: boolean
  /** 原报告的重放输入。 */ research?: ResearchParameters
  /** 管理页保存或从另一模式携带的参数。 */ draft?: Pick<ResearchParameters, 'values' | 'instruments' | 'benchmarks'>
}) {
  const fields = Object.entries(item.parameters ?? {})
  const replay = backtest ? research : undefined
  const missing = research ? fields.filter(([key, field]) => field.editable !== false && savedValue(field, research.values[key]) === undefined).map(([, field]) => field.label) : []
  if (replay) {
    if (!replay.instruments && !item.fixed_instruments) missing.push('交易标的')
    if (!replay.benchmarks) missing.push('业绩基准')
    if (item.engine === 'cta' && !replay.slippage) missing.push('模拟滑点')
  }
  return <>
    {research ? <p>参数取自所选报告。{missing.length ? `请核对当前版本的默认值：${missing.join('、')}。` : ''}
      {replay ? item.fixed_instruments ? '固定标的沿用当前清单。' : '请核对本次标的、基准和回测条件。' : '标的与业绩基准请按本次配置核对。'}</p> : null}
    <p>运行时 <code>{runtimeTag(item.runtime)}</code></p>
    {runtimeTag(item.runtime) === 'wtgo' && item.entrypoint
      ? <p>注册入口 <code>{item.entrypoint}</code></p>
      : item.entry && <p>启动脚本 <code>{item.entry}</code></p>}
    {backtest && <>
      <label>开始日期<input type="date" name="start" required defaultValue={research?.start ?? item.start} /></label>
      <label>结束日期<input type="date" name="end" required defaultValue={research?.end ?? item.end} /></label>
    </>}
    {item.parameters && <>
      <label>交易标的<input name="instrument" required readOnly={item.fixed_instruments} defaultValue={(item.fixed_instruments ? item.instruments : draft?.instruments ?? replay?.instruments ?? item.instruments)?.join(', ')} /></label>
      <label>业绩基准（多个用逗号分隔）<input name="benchmarks" defaultValue={(draft?.benchmarks ?? replay?.benchmarks ?? item.benchmarks)?.join(', ')} /></label>
      {fields.map(([key, field]) => {
        const value = savedValue(field, draft?.values[key] ?? research?.values[key]) ?? field.default
        const step = field.type === 'integer' ? 1 : 'any'
        return <label key={key}>{field.label}{field.modes?.length === 1 ? (field.modes[0] === 'online' ? '（仅在线）' : '（仅回测）') : ''}
          {field.type === 'boolean' ? (
            <input type="checkbox" name={key} disabled={field.editable === false} defaultChecked={value === true} />
          ) : field.options?.length ? (
            <select name={key} disabled={field.editable === false} defaultValue={String(value)}>
              {field.options.map(opt => <option key={String(opt)} value={String(opt)}>{backtestValue(key, opt)}</option>)}
            </select>
          ) : (
            <input name={key} type={field.type === 'string' ? 'text' : 'number'} step={step}
              required={field.type !== 'string' || Boolean(field.default)} min={field.min} max={field.max} disabled={field.editable === false} defaultValue={String(value)} />
          )}
        </label>
      })}
      {backtest && item.engine === 'cta' && <>
        <label>模拟滑点<input name="slippage" type="number" min="0" step="1" max="2147483647" defaultValue={replay?.slippage?.value ?? 0} required /></label>
        <label>滑点单位<select name="slippageUnit" defaultValue={replay?.slippage?.unit ?? 'ticks'}><option value="ticks">跳</option><option value="bps">万分比</option></select></label>
      </>}
    </>}
  </>
}

export function formOptions(item: Choice, data: FormData) {
  if (!item.parameters) return { instruments: [] as string[], benchmarks: [] as string[], parameters: {} as Record<string, unknown>, slippage: undefined }
  const parameters = Object.fromEntries(Object.entries(item.parameters).map(([key, field]) => {
    if (field.editable === false) return [key, field.default]
    const raw = data.get(key)
    return [key, field.type === 'boolean' ? raw === 'on' : field.type === 'string' ? String(raw ?? '') : Number(raw)]
  }))
  return {
    instruments: String(data.get('instrument')).split(/[,，]/).map(s => s.trim()).filter(Boolean),
    benchmarks: String(data.get('benchmarks') ?? '').split(/[,，]/).map(s => s.trim()).filter(Boolean),
    parameters,
    ...(data.has('slippage') ? { slippage: { value: Number(data.get('slippage')), unit: data.get('slippageUnit') } } : {}),
  }
}

type SelectedStrategy = StrategyDefinition & { historyOnly?: boolean }
type Operation = {
  stop_timeout?: boolean
  operation_id: string; action: 'start' | 'stop'; group_id: string; run_id?: string | null
  state: 'accepted' | 'running' | 'succeeded' | 'failed' | 'unknown'; message?: string
}

/** 已选组的本地输入及服务端预览凭证。 */
type LocalStartDraft = {
  /** 预览时核对的资金和持仓基线。 */ allocation_preview?: AllocationPreview | null
  /** 新控制端签发的一次性预览编号。 */ preview_id?: string
  /** 目标组合。 */ group_id: string
  /** 策略编号。 */ strategy: string
  /** 精确版本。 */ version: string | null
  /** 运行时。 */ runtime?: Choice['runtime']
  /** 入口。 */ entry?: string
  /** wtgo 注册入口。 */ entrypoint?: string
  /** 交易标的。 */ instruments: string[]
  /** 业绩基准。 */ benchmarks: string[]
  /** 参数摘要。 */ parameters: Record<string, unknown>
  /** 与上次运行的差异。 */ parameter_differences: Record<string, { /** 原值。 */ previous: unknown; /** 新值。 */ value: unknown }>
  /** 脱敏执行目标。 */ deployment_target?: DeploymentTarget | null
  /** 复用当前登记。 */ reuse: boolean
  /** 预览与确认共用的显式输入。 */ requestPayload: Partial<Pick<LocalStartDraft, 'strategy' | 'instruments' | 'benchmarks' | 'parameters'>> & {
    /** 指定版本，复用登记时省略。 */ version?: string
  }
}

/** 本机控制能力和组运行事实。 */
export type ControlAccess = {
  /** 当前授权。 */ enabled: boolean
  /** 服务端支持绑定会话的预检。 */ preview_supported?: boolean
  /** 启动准入。 */ start_enabled?: boolean
  /** 启动阻断原因。 */ start_blocker?: string | null
  /** 停止授权。 */ stop_enabled?: boolean
  /** 目标槽。 */ group_id?: string | null
  /** 可选策略。 */ strategies?: Choice[]
  /** 已注册的运行。 */ current_run?: CurrentRun | null
}

class ActionRequestError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

export async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(method === 'GET' ? 8000 : 15_000)
  const response = await consoleFetch('/v1/ui/' + path, {
    method, cache: 'no-store', signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const result = await response.json().catch(() => undefined)
  if (!response.ok) {
    const detail = result?.detail ?? result
    const message = typeof detail === 'string' ? detail : detail && typeof detail.message === 'string' ? detail.message : '观衡请求失败'
    throw new ActionRequestError(response.status, detail?.field ? `${detail.field} · ${message}` : message)
  }
  if (result === undefined) throw new Error('观衡响应格式无效')
  return result
}

function allowedChoice<T extends Choice>(choices: T[] | undefined, selected?: SelectedStrategy) {
  if (!selected || selected.historyOnly) return undefined
  return Array.isArray(choices) ? choices.find(item => item.id === selected.strategy_id
    && (item.strategy_version ?? null) === selected.strategy_version) : undefined
}

function ParameterList({ values }: { values: Record<string, unknown> }) {
  const entries = Object.entries(values).filter(([, value]) => value !== undefined)
  return <dl className="run-summary-values">{entries.map(([label, value]) => <div key={label}>
    <dt>{label}</dt><dd>{value == null ? '未知' : typeof value === 'object' ? JSON.stringify(value) : String(value)}</dd>
  </div>)}</dl>
}

function taskIsTerminal(state?: JobState) {
  return state === 'completed' || state === 'failed' || state === 'cancelled'
}

const backtestSources = {
  sample_csv: '本地示例行情', wt_local: 'WT 本地行情',
}
type BacktestChoice = Choice & { market_data?: { mode: keyof typeof backtestSources } }
type BacktestPreview = {
  key: string; strategy: string; item: BacktestChoice
  body: {
    strategy: string; strategy_version?: string; start: string; end: string
    instruments?: string[]; benchmarks?: string[]; parameters?: Record<string, unknown>
    slippage?: { value: number; unit: FormDataEntryValue | null }
  }
}

function BacktestParameters({ preview, research }: { preview: BacktestPreview; research?: ResearchParameters }) {
  const { item, body } = preview
  const fields = Object.entries(body.parameters ?? {}).filter(([key, value]) => !research || value !== research.values[key])
  if (!fields.length) return research ? <p>参数与报告一致。</p> : null
  return <dl className="run-summary-values">{fields.map(([key, value]) => <div key={key}>
    <dt>{item.parameters?.[key]?.label ?? key}</dt>
    <dd>{research ? `报告 ${backtestValue(key, research.values[key])} → 本次 ` : ''}{backtestValue(key, value)}</dd>
  </div>)}</dl>
}

export function BacktestLauncher({ selectedStrategy, research, onClearResearch }: {
  selectedStrategy?: SelectedStrategy; research?: ResearchParameters; onClearResearch?: () => void
}) {
  const [params, setParams] = useSearchParams()
  const job = params.get('job')
  const { permissions } = useWorkspaceAccess()
  const [form, setForm] = useState(Boolean(research))
  const [filter, setFilter] = useState('')
  const [preview, setPreview] = useState<BacktestPreview>()
  const [cancel, setCancel] = useState<string>()
  const [sending, setSending] = useState(false)
  const busy = useRef(false)
  const visible = useRef(false)
  useEffect(() => { visible.current = true; return () => { visible.current = false } }, [])
  const [error, setError] = useState('')
  const client = useQueryClient()
  const allowed = permissions?.backtest.enabled !== false
  const choices = useQuery({ queryKey: ['backtest-runners'], queryFn: ({ signal }) => request<BacktestChoice[]>('backtest-jobs', 'GET', undefined, signal),
    enabled: form && allowed, retry: false })
  const status = useQuery({ queryKey: ['backtest-job', job], enabled: Boolean(job),
    queryFn: ({ signal }) => request<Job>('backtest-jobs/' + encodeURIComponent(job!), 'GET', undefined, signal), retry: false,
    refetchInterval: q => q.state.error || taskIsTerminal(q.state.data?.state) ? false : 1000 })
  const tasks = useBacktestTasks(filter, Boolean(permissions) && !job)
  const result = status.data?.state === 'completed' ? status.data.run_id : undefined
  useEffect(() => {
    if (!job || !result) return
    let active = true
    void client.invalidateQueries({ queryKey: ['native-backtest-archive-summaries'] }).then(() => {
      if (active) setParams(current => {
        const next = new URLSearchParams(current)
        next.delete('job'); next.delete('compare'); next.delete('strategy'); next.set('run', result)
        return next
      }, { replace: true })
    })
    return () => { active = false }
  }, [job, result, client, setParams])

  const selectionKey = selectedStrategy && strategyKey(selectedStrategy)
  useEffect(() => {
    setPreview(undefined)
    setError('')
  }, [selectionKey])
  const reused = research?.strategy === selectionKey ? research : undefined
  const visiblePreview = preview?.strategy === selectionKey ? preview : undefined
  const marketMode = visiblePreview?.item.market_data?.mode
  const slippage = visiblePreview?.body.slippage
  const selected = allowedChoice(choices.data, selectedStrategy)
  const [allTasks, setAllTasks] = useState(false)
  const visibleTasks = Array.isArray(tasks.data) ? tasks.data.filter(task =>
    allTasks || !selectedStrategy || (task.strategy === selectedStrategy.strategy_id
      && (task.strategy_version ?? null) === selectedStrategy.strategy_version)) : []
  function openJob(key?: string) {
    if (!visible.current) return
    const next = new URLSearchParams(params)
    if (key) next.set('job', key); else next.delete('job')
    setParams(next)
  }
  function prepare(data: FormData) {
    if (!selected || !selectionKey) return
    const start = String(data.get('start')), end = String(data.get('end'))
    if (end < start) { setError('结束日期早于开始日期'); return }
    setError('')
    setPreview({ key: crypto.randomUUID(), strategy: selectionKey, item: selected,
      body: { strategy: selected.id, strategy_version: selected.strategy_version ?? undefined, start, end, ...formOptions(selected, data) } })
  }
  function setWorking(next: boolean) { busy.current = next; setSending(next) }
  async function launch() {
    if (!visiblePreview || !allowed || busy.current) return
    setWorking(true)
    setError('')
    const { key, body } = visiblePreview
    try {
      const submitted = await request<Job>('backtest-jobs/' + key, 'PUT', body)
      client.setQueryData(['backtest-job', key], submitted)
      setForm(false)
      setPreview(undefined)
      openJob(key)
      onClearResearch?.()
      void client.invalidateQueries({ queryKey: ['backtest-tasks'] })
    } catch (e) {
      if (!(e instanceof ActionRequestError)) {
        setForm(false)
        setPreview(undefined)
        setError('提交结果待核实，正在查询原任务。')
        openJob(key)
      } else setError(e.message)
    } finally { setWorking(false) }
  }
  async function cancelJob() {
    if (!job || cancel !== job || busy.current) return
    setWorking(true)
    setError('')
    try {
      const stopped = await request<Job>('backtest-tasks/' + encodeURIComponent(job) + '/cancel', 'POST')
      client.setQueryData(['backtest-job', job], stopped)
    } catch (e) {
      setError(e instanceof ActionRequestError && e.status < 500 ? e.message : '取消结果待核实，正在查询原任务。')
    } finally {
      setWorking(false)
      setCancel(undefined)
      void status.refetch()
      void client.invalidateQueries({ queryKey: ['backtest-tasks'] })
    }
  }

  if (job) return <section className="surface-card run-summary" aria-label="回测任务进度">
    <h2>回测任务</h2><small>{job}</small>
    {status.data?.strategy && <p>{status.data.strategy} · {status.data.strategy_version ?? '版本未记录'} · {status.data.start} 至 {status.data.end}</p>}
    {status.data?.state === 'completed' && !status.data.archived && !result && <p role="alert">尚未取得报告编号，请核对回测归档。</p>}
    <p role="status">{status.isError ? '回测状态待核实' : status.data ? taskStates[status.data.state] : '正在查询回测进度…'}</p>
    {status.isError ? <p role="alert">{status.error.message} <button onClick={() => void status.refetch()}>核对原任务</button></p> : null}
    {!status.isError && status.data?.state === 'running' && status.data.progress && <ReplayProgress sample={status.data.progress} />}
    {status.data?.message ? <p>{status.data.message}</p> : null}
    {error ? <p role="alert">{error}</p> : null}
    {cancel === job ? <div className="run-actions"><button onClick={() => void cancelJob()} disabled={sending}>确认取消任务</button>
      <button onClick={() => setCancel(undefined)} disabled={sending}>继续等待</button></div>
      : !status.isError && status.data && !taskIsTerminal(status.data.state) && status.data.state !== 'cancelling'
        ? <button onClick={() => setCancel(job)}>取消任务</button> : null}
    <button onClick={() => { setCancel(undefined); setError(''); openJob() }}>返回回测列表</button>
  </section>

  return <>
    {visiblePreview ? <section className="surface-card run-summary" aria-label="回测参数预览">
      <h2>确认回测参数</h2><p>{selectedStrategy?.display_name} · {selectedStrategy?.strategy_version ?? '版本未提供'}</p>
      <p>运行时 <code>{runtimeTag(visiblePreview.item.runtime)}</code></p>
      {runtimeTag(visiblePreview.item.runtime) === 'wtgo' && visiblePreview.item.entrypoint
        ? <p>注册入口 <code>{visiblePreview.item.entrypoint}</code></p>
        : null}
      <ParameterList values={{ 开始日期: visiblePreview.body.start, 结束日期: visiblePreview.body.end,
        ...(runtimeTag(visiblePreview.item.runtime) === 'wtgo' && visiblePreview.item.entrypoint
          ? {}
          : visiblePreview.item.entry ? { 启动脚本: visiblePreview.item.entry } : {}),
        ...(marketMode && Object.hasOwn(backtestSources, marketMode) ? { 行情来源: backtestSources[marketMode] } : {}),
        ...(visiblePreview.body.instruments ? { 交易标的: visiblePreview.body.instruments.join('、') } : {}),
        ...(visiblePreview.body.benchmarks ? { 业绩基准: visiblePreview.body.benchmarks.join('、') || '无' } : {}),
        ...(slippage ? { 模拟滑点: slippage.unit === 'bps' ? `万分之 ${slippage.value}` : `${slippage.value} 跳` } : {}),
      }} />
      <BacktestParameters preview={visiblePreview} />
      {reused ? <details><summary>与报告参数比较</summary><BacktestParameters preview={visiblePreview} research={reused} /></details> : null}
      <div className="run-actions"><button onClick={() => void launch()} disabled={sending || !allowed}>确认运行回测</button>
        <button onClick={() => setPreview(undefined)} disabled={sending}>返回修改</button></div>
    </section> : null}
    {form ? <form className="bt-run-form" hidden={Boolean(visiblePreview)} onSubmit={e => { e.preventDefault(); prepare(new FormData(e.currentTarget)) }}>
      <p>{selectedStrategy?.display_name} · {selectedStrategy?.strategy_version ?? '版本未提供'}</p>
      {selected && <RunFields key={selectionKey} item={selected} backtest research={reused} />}
      <button disabled={!allowed || !selected || Boolean(selected.unavailable)}>预览回测参数</button>
      <button type="button" onClick={() => { setForm(false); setPreview(undefined); setError(''); onClearResearch?.() }}>取消新建回测</button>
      {choices.isPending ? <p role="status">正在核对所选回测版本…</p> : null}
      {choices.isSuccess && !selected ? <p role="status">所选策略版本没有可用回测入口。</p> : null}
      {selected?.unavailable || choices.isError ? <p role="alert">{selected?.unavailable ?? choices.error?.message}</p> : null}
    </form> : <button onClick={() => setForm(true)} disabled={!allowed || !selectedStrategy || selectedStrategy.historyOnly}
      title={permissions?.backtest.reason ?? undefined}>新建回测</button>}
    {error ? <p role="alert">{error}</p> : null}
    {permissions ? <section className="surface-card run-summary" aria-label="回测任务列表">
      <div className="run-actions"><h2>回测任务</h2><label>范围<select value={allTasks ? 'all' : 'selected'} onChange={e => setAllTasks(e.target.value === 'all')}>
        <option value="selected">当前策略版本</option><option value="all">全部策略</option></select></label><label>状态<select value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="">全部</option>{Object.entries(taskStates).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label></div>
      {tasks.isError ? <p role="status">回测任务暂无法读取。<button onClick={() => void tasks.refetch()}>重新读取任务</button></p>
        : Array.isArray(tasks.data) ? visibleTasks.length ? <ul className="backtest-task-list">{visibleTasks.map(task => <li key={task.key}>
          <Link to={'/backtests?' + new URLSearchParams({ job: task.key, ...(task.strategy && task.strategy_version
              ? { strategy: strategyKey({ strategy_id: task.strategy, strategy_version: task.strategy_version }) } : {}) })}>
            {task.strategy ? `${task.strategy} · ` : ''}{taskStates[task.state]} · {task.key.slice(0, 8)}
          </Link>
          <small>{task.strategy_version} {task.start && task.end && task.start + ' 至 ' + task.end}</small>
          {task.accepted_at && <small>提交于 {absoluteChinaTime(task.accepted_at)}</small>}
          {task.message ? <small>{task.message}</small> : null}
        </li>)}</ul> : <p>当前筛选下暂无任务。</p> : <p role="status">正在读取任务…</p>}
    </section> : null}
  </>
}

const operationStorageKey = 'guanheng.strategy.operation'
function readOperation(groupId: string) {
  try { return sessionStorage.getItem(`${operationStorageKey}:${groupId}`) ?? sessionStorage.getItem(operationStorageKey) ?? undefined }
  catch { return undefined }
}
export function keepOperation(groupId: string, key: string) {
  try { sessionStorage.setItem(`${operationStorageKey}:${groupId}`, key) }
  catch { /* 当前页面仍可按原操作编号核对。 */ }
}
function forgetOperation(groupId: string, key: string) {
  try {
    for (const storageKey of [`${operationStorageKey}:${groupId}`, operationStorageKey]) {
      if (sessionStorage.getItem(storageKey) === key) sessionStorage.removeItem(storageKey)
    }
  }
  catch { /* 当前页面仍可按原操作编号核对。 */ }
}
const operationStates = { accepted: '已接收', running: '执行中', succeeded: '已核实完成', failed: '失败', unknown: '待核实' } as const

function formatEnvironment(env?: string | null) {
  return env === 'simulation' ? '仿真' : env === 'live' ? '实盘' : env || undefined
}

export function GroupControl({ group, groupId, currentRun, selectedStrategy, refresh, definitionVersion = 0 }: {
  group?: string; groupId?: string; currentRun?: CurrentRun | null; selectedStrategy?: SelectedStrategy; refresh: () => void; definitionVersion?: number
}) {
  const { permissions, account, accountGeneration, onlineResearch, setOnlineResearch } = useWorkspaceAccess()
  const viewKey = JSON.stringify([accountGeneration, account?.scope_id, account?.trading_day])
  const access = useQuery({ queryKey: groupId ? ['strategy-control', groupId] : ['strategy-control'],
    queryFn: ({ signal }) => request<ControlAccess>('strategy-control' + (groupId ? '?group_id=' + encodeURIComponent(groupId) : ''), 'GET', undefined, signal), retry: false,
    refetchInterval: 5000 })
  const [busy, setBusy] = useState(false)
  const inFlight = useRef(false)
  const [message, setMessage] = useState('')
  const [tracked, setTracked] = useState<{ groupId: string; id?: string }>()
  const [pending, setPending] = useState<{ selection: string | undefined; viewKey: string; definitionVersion: number; draft: LocalStartDraft }>()
  const [stoppingRun, setStoppingRun] = useState<string>()
  const [forceRequest, setForceRequest] = useState<string>()
  const [reuse, setReuse] = useState(false)
  const client = useQueryClient()
  const bound = groupId || access.data?.group_id || currentRun?.group_id || group
  const operationId = tracked?.groupId === bound ? tracked?.id : bound ? readOperation(bound) : undefined
  if (bound && tracked?.groupId !== bound) setTracked({ groupId: bound, id: operationId })
  const operation = useQuery({ queryKey: ['strategy-operation', operationId], enabled: Boolean(operationId),
    queryFn: ({ signal }) => request<Operation>('strategy-control/operations/' + encodeURIComponent(operationId!), 'GET', undefined, signal),
    refetchInterval: q => !q.state.error && q.state.data?.group_id === bound && ['accepted', 'running'].includes(q.state.data?.state ?? '') ? 1000 : false,
    retry: false })
  const operationData = operation.data?.group_id === bound ? operation.data : undefined
  const operationMissing = operation.error instanceof ActionRequestError && operation.error.status === 404
  const watching = Boolean(operationId) && !operation.isError && (operation.isPending
    || operationData?.state === 'accepted' || operationData?.state === 'running')
  useEffect(() => {
    if (!bound || !operationId || watching || (!operationData && !operationMissing)) return
    if (!(operationData?.stop_timeout && operationData.state === 'unknown')) forgetOperation(bound, operationId)
    if (operationData?.state === 'succeeded' || operationData?.state === 'failed') setMessage('')
    void client.invalidateQueries({ queryKey: ['independent-operations'] })
    void client.invalidateQueries({ queryKey: ['strategy-control'] })
  }, [bound, client, operationId, watching, operationMissing, operationData?.state, operationData?.stop_timeout])
  const selection = selectedStrategy && strategyKey(selectedStrategy)
  const research = onlineResearch?.strategy === selection ? onlineResearch : undefined
  const selected = allowedChoice(access.data?.strategies, selectedStrategy)
  const registered = access.data?.current_run
  const scopedRun = currentRun?.group_id === bound ? currentRun : undefined
  const run = registered?.group_id === bound && (!scopedRun?.observed_at || (registered?.observed_at ?? '') > scopedRun.observed_at)
    ? registered : scopedRun
  const stopped = run?.state === 'stopped' || run?.state === 'unregistered'
  const runId = run?.run_id
  const reflected = operationData?.state === 'unknown' && operationData.run_id === runId
    && (operationData.action === 'stop' ? stopped : run?.state === 'running' || run?.state === 'awaiting_report')
  const recheck = operation.refetch
  useEffect(() => {
    if (reflected) void recheck()
  }, [reflected, recheck])
  const canReuse = run?.state === 'stopped' && Boolean(run.settings)
  const allowed = permissions?.strategy.enabled !== false && access.isSuccess
  const canStart = allowed && Boolean(access.data?.start_enabled && stopped && bound && access.data.group_id === bound && !watching)
  const stopping = watching && operationData?.action === 'stop' && operationData.run_id === runId
  const canStop = Boolean(access.data?.stop_enabled && runId && !stopped && !run?.target_conflict
    && bound && access.data?.group_id === bound && !stopping)
  const timedOut = canStop && operationData?.action === 'stop' && operationData.state === 'unknown'
    && operationData.run_id === runId && operationData.stop_timeout ? operationData.operation_id : undefined
  const draft = pending?.selection === selection && pending?.viewKey === viewKey && pending.definitionVersion === definitionVersion
    && pending.draft.group_id === bound && stopped ? pending.draft : undefined

  function clearPreview() { setPending(undefined) }
  useEffect(() => {
    if (pending && !draft) {
      clearPreview()
      setMessage(pending.viewKey !== viewKey ? '查看账户已变化，请重新核对执行参数。' : '策略或运行状态已变化，请重新核对。')
    }
  }, [pending, draft, viewKey])

  const startChoice = reuse && canReuse ? undefined : selected
  const staticTarget = draft?.deployment_target ?? selected?.deployment_target
  const mode = staticTarget?.execution_mode
  const environment = formatEnvironment(staticTarget?.account_environment)

  function setWorking(next: boolean) { inFlight.current = next; setBusy(next) }
  const inventory = useRef<HTMLFormElement>(null)
  const [tabId] = useState(() => crypto.randomUUID())
  async function previewStart(next: NonNullable<typeof pending>) {
    if (!access.data?.preview_supported) {
      setPending(next)
      return
    }
    setWorking(true)
    const input = next.draft
    try {
      const result = await request<DeploymentTarget & Pick<LocalStartDraft, 'preview_id' | 'allocation_preview'>>(
        'strategy-control/preview', 'POST', { action: 'start', group_id: input.group_id, tab_id: tabId,
          expected_execution_mode: input.deployment_target?.execution_mode,
          expected_deployment_digest: input.deployment_target?.deployment_digest, ...input.requestPayload })
      if (!result.preview_id) throw Error('未取得启动预览，请重试')
      setPending({ ...next, draft: { ...input, deployment_target: result, preview_id: result.preview_id,
        allocation_preview: result.allocation_preview } })
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '预览失败，请重试')
    } finally { setWorking(false) }
  }
  function prepare(data: FormData) {
    if (inFlight.current || !canStart || !bound || (!startChoice && !(reuse && canReuse))) return
    setMessage('')
    if (startChoice) {
      if (startChoice.unavailable) {
        setMessage(startChoice.unavailable)
        return
      }
      const parsed = formOptions(startChoice, data)
      const baselineParams = run?.strategy_id === startChoice.id && run?.settings?.parameters
        ? run.settings.parameters
        : Object.fromEntries(Object.entries(startChoice.parameters ?? {}).map(([k, f]) => [k, f.default]))
      const differences = Object.fromEntries(
        Object.entries(parsed.parameters)
          .filter(([k, v]) => baselineParams[k] !== v)
          .map(([k, v]) => [k, { previous: baselineParams[k], value: v }]),
      )
      void previewStart({
        selection,
        viewKey,
        definitionVersion,
        draft: {
          group_id: bound,
          strategy: startChoice.id,
          version: startChoice.strategy_version ?? null,
          runtime: startChoice.runtime,
          entry: startChoice.entry,
          entrypoint: startChoice.entrypoint,
          instruments: parsed.instruments,
          benchmarks: parsed.benchmarks,
          parameters: parsed.parameters,
          parameter_differences: differences,
          deployment_target: startChoice.deployment_target,
          reuse: false,
          requestPayload: {
            strategy: startChoice.id,
            version: startChoice.strategy_version ?? undefined,
            instruments: parsed.instruments,
            benchmarks: parsed.benchmarks,
            parameters: parsed.parameters,
          },
        },
      })
      return
    }
    if (reuse && canReuse && run?.settings) {
      const strategies = access.data?.strategies ?? []
      const reuseChoice = strategies.find(c => c.id === run.strategy_id)
      if (reuseChoice?.unavailable) {
        setMessage(reuseChoice.unavailable)
        return
      }
      void previewStart({
        selection,
        viewKey,
        definitionVersion,
        draft: {
          group_id: bound,
          strategy: run.strategy_id ?? '',
          version: run.strategy_version ?? null,
          runtime: reuseChoice?.runtime,
          entry: run.settings.entry,
          entrypoint: reuseChoice?.entrypoint,
          instruments: run.settings.instruments,
          benchmarks: run.settings.benchmarks,
          parameters: run.settings.parameters,
          parameter_differences: {},
          deployment_target: reuseChoice?.deployment_target,
          reuse: true,
          requestPayload: {},
        },
      })
    }
  }

  async function submit(action: 'start' | 'stop') {
    if (!bound || inFlight.current) return
    if (action === 'start' && (!canStart || !draft || draft.group_id !== bound)) return
    if (action === 'stop' && (!canStop || !runId || stoppingRun !== runId)) return
    if (action === 'stop' && forceRequest && forceRequest !== timedOut) return
    let takeover
    try {
      if (action === 'start') takeover = collectInventoryQuantities(draft?.allocation_preview, inventory.current)
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '请核对接管股数')
      return
    }
    const operation_id = crypto.randomUUID()
    const body = action === 'start'
      ? {
        operation_id,
        action,
        group_id: bound,
        ...(draft!.deployment_target?.execution_mode
          ? { expected_execution_mode: draft!.deployment_target.execution_mode }
          : {}),
        ...(draft!.deployment_target?.deployment_digest
          ? { expected_deployment_digest: draft!.deployment_target.deployment_digest }
          : {}),
        ...(draft!.preview_id ? { preview_id: draft!.preview_id, tab_id: tabId } : {}),
        ...draft!.requestPayload,
        ...takeover,
      }
      : { operation_id, action, group_id: bound, run_id: runId, ...(forceRequest ? { force_after: forceRequest } : {}) }
    setWorking(true)
    setMessage('')
    keepOperation(bound, operation_id)
    try {
      const result = await request<Operation>('strategy-control', 'POST', body)
      if (result.group_id !== bound) throw new Error('策略组已变化')
      if (action === 'start') setOnlineResearch?.(undefined)
      client.setQueryData(['strategy-operation', operation_id], result)
      setTracked({ groupId: bound, id: operation_id })
    } catch (e) {
      if (e instanceof ActionRequestError && e.status < 500) {
        setMessage(e.message)
        forgetOperation(bound, operation_id)
        setTracked({ groupId: bound })
      } else {
        setTracked({ groupId: bound, id: operation_id })
        setMessage(e instanceof ActionRequestError ? e.message : '提交结果待核实，请核对原操作。')
      }
    } finally {
      setWorking(false)
      clearPreview()
      setStoppingRun(undefined)
      setForceRequest(undefined)
      void access.refetch()
      refresh()
    }
  }

  const strategies = access.data?.strategies ?? []
  const runningChoice = strategies.find(c => c.id === run?.strategy_id) ?? selected
  const draftChoice = strategies.find(c => c.id === draft?.strategy) ?? selected

  return <section className="surface-card run-summary" aria-label="策略组控制">
    <h2>在线策略组</h2>
    <p role="status">{runLabel(run)}{run?.observed_at ? <small> · {absoluteChinaTime(run.observed_at)}</small> : null}</p>
    {run?.launch_source === 'cli' && !stopped ? <p role="status">当前实例由命令行直接启动，可在此页面实时观察或发起排空停止。</p> : null}
    {!stopped && run?.settings ? <details><summary>当前生效参数</summary>
      <ParameterList values={{
        交易标的: run.settings.instruments?.join('、'),
        业绩基准: run.settings.benchmarks?.join('、') || '无',
        ...Object.fromEntries(Object.entries(run.settings.parameters ?? {}).map(([k, v]) => [runningChoice?.parameters?.[k]?.label ?? k, backtestValue(k, v)])),
      }} />
    </details> : null}
    {staticTarget && stopped ? <ParameterList values={{
      执行方式: mode ? executionModeNames[mode] : (staticTarget.enable_execution ? '按本机部署路由执行' : executionModeNames.read_only),
      策略属性: selected?.read_only ? '仅观察策略（只读）' : undefined,
      执行账户绑定: staticTarget.binding_id ?? undefined,
      执行环境: environment,
    }} /> : null}
    {access.isError ? <p role="alert">暂时无法核验策略控制权限。<button onClick={() => void access.refetch()}>重新核实</button></p> : null}
    {!allowed && permissions?.strategy.reason ? <p>{permissions.strategy.reason}</p> : null}
    {access.data?.enabled === false && !canStop ? <p>当前监控配置为只读</p> : null}
    {stopped && access.data?.enabled && access.data.start_enabled === false ? <p>{access.data.start_blocker || '当前未开放新启动。'} <Link to="/operations">查看系统状态</Link></p> : null}
    {run?.last_error && (!operationData || operationData.message !== run.last_error) ? <p role="alert">{run.last_error}</p> : null}
    {run && !stopped && (!runId || run.target_conflict) ? <p role="alert">
      {run.target_conflict ? '运行登记与当前目标冲突' : '缺少可核实的运行编号'}，请在 WatchDog 核对策略组及进程后停止。
    </p> : null}
    {operationId && (operationData || operation.isPending || operation.isError) ? <div className="run-operation-status" role="status">
      {operation.isError ? '原操作结果待核实' : operationData ? `${operationData.action === 'start' ? '启动' : '停止'} · ${operationStates[operationData.state]}` : '正在查询操作状态…'}
      {operationData?.message ? <p>{operationData.message}</p> : null}
      {operationMissing ? <p>未找到原操作，请核对策略组当前状态。</p> : null}
      {operation.isError || operationData?.state === 'unknown' ? <button onClick={() => void operation.refetch()}>核对原操作</button> : null}
    </div> : null}
    {message ? <p role="alert">{message}</p> : null}
    {draft && !watching ? <section className="run-confirmation" aria-label="策略启动预览">
      <h3>确认启动参数</h3>
      {mode === 'qmt_counter' && <p role="alert">当前部署路由为券商柜台执行，策略启动对账通过后可能发送真实委托。启用托管采集时，正常收盘后策略将在下一交易日重新核验并自动启动。手动停止可取消自动恢复。</p>}
      <p>运行时 <code>{runtimeTag(draft.runtime ?? draftChoice?.runtime)}</code></p>
      {runtimeTag(draft.runtime ?? draftChoice?.runtime) === 'wtgo' && (draft.entrypoint ?? draftChoice?.entrypoint)
        ? <p>注册入口 <code>{draft.entrypoint ?? draftChoice?.entrypoint}</code></p>
        : null}
      <ParameterList values={{
        策略: draft.strategy,
        版本: draft.version,
        ...(runtimeTag(draft.runtime ?? draftChoice?.runtime) === 'wtgo' && (draft.entrypoint ?? draftChoice?.entrypoint)
          ? {}
          : { 启动脚本: draft.entry }),
        交易标的: draft.instruments?.join('、'),
        业绩基准: draft.benchmarks?.join('、') || '无',
        执行方式: mode ? executionModeNames[mode] : (draft.deployment_target?.enable_execution ? '按本机部署路由执行' : undefined),
        执行账户绑定: draft.deployment_target?.binding_id ?? undefined,
        执行环境: formatEnvironment(draft.deployment_target?.account_environment),
        查看账户: account?.label,
        ...Object.fromEntries(Object.entries(draft.parameters).map(([key, value]) =>
          [draftChoice?.parameters?.[key]?.label ?? key, backtestValue(key, value)])),
      }} />
      {Object.keys(draft.parameter_differences).length ? <details><summary>参数差异</summary>
        <ParameterList values={Object.fromEntries(Object.entries(draft.parameter_differences).map(([key, change]) =>
          [draftChoice?.parameters?.[key]?.label ?? key, `原值 ${backtestValue(key, change.previous)} → 本次 ${backtestValue(key, change.value)}`]))} /></details> : null}
      <AllocationPreviewSection key={draft.preview_id} preview={draft.allocation_preview} formRef={inventory} />
      <div className="run-actions"><button disabled={busy || !canStart || draft.allocation_preview?.status === 'error'} onClick={() => void submit('start')}>确认启动策略组</button>
        <button disabled={busy} onClick={clearPreview}>取消预览</button></div>
    </section> : stoppingRun && stoppingRun === runId ? <section className="run-confirmation" aria-label="确认停止策略组">
      <h3>停止本次运行</h3><p>{runId}</p><p>进程退出后请核对账户未完成委托。 <Link to="/orders?status=working">查看在挂委托</Link></p>
      {forceRequest && <p role="alert">强制结束可能中断成交记录保存和对账，在挂委托仍可能成交。</p>}
      <div className="run-actions"><button disabled={busy || !canStop || Boolean(forceRequest && forceRequest !== timedOut)} onClick={() => void submit('stop')}>
        {forceRequest ? '确认强制结束' : '确认停止策略组'}</button>
        <button disabled={busy} onClick={() => { setStoppingRun(undefined); setForceRequest(undefined) }}>{forceRequest ? '继续等待' : '继续运行'}</button></div>
    </section> : canStop ? <button disabled={busy} onClick={() => { setForceRequest(timedOut); setStoppingRun(runId ?? undefined) }}>
      {timedOut ? '强制结束策略进程' : '停止策略组'}</button> : null}
    {stopped ? <form className="bt-run-form" hidden={Boolean(draft && !watching)}
      onSubmit={event => { event.preventDefault(); prepare(new FormData(event.currentTarget)) }}>
      <fieldset disabled={busy || !canStart}><legend>待启动参数</legend>
        {research ? <button type="button" onClick={() => setOnlineResearch?.(undefined)}>取消带入报告参数</button> : null}
        {canReuse ? <label><input type="checkbox" checked={reuse} onChange={e => setReuse(e.target.checked)} />复用已有登记</label> : null}
        {startChoice ? <RunFields key={selection + (research?.report ?? '')} item={startChoice} research={research} /> : !reuse && <p>所选策略版本没有可用在线入口。</p>}
      </fieldset>
      <button disabled={busy || !canStart || Boolean(startChoice?.unavailable) || (!startChoice && !(reuse && canReuse))}>预览启动</button>
      {startChoice?.unavailable ? <p>{startChoice.unavailable}</p> : null}
    </form> : null}
  </section>
}
