import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { absoluteChinaTime } from '../components/RelativeTime'
import { executionModeNames, runLabel, type CurrentRun, type ExecutionMode } from './currentRun'
import { strategyKey } from './StrategyPicker'
import type { StrategyDefinition } from './strategyCatalogApi'
import { useWorkspaceAccess, type ResearchParameters } from './workspaceAccess'
import './run-controls.css'

type Field = { label: string; type: 'integer' | 'number' | 'boolean' | 'string'; default: string | number | boolean; editable?: boolean; min?: number; max?: number }
type Choice = { id: string; strategy_version?: string | null; name: string; unavailable: string | null; engine?: string; entry?: string; start?:string; end?:string; instruments?:string[]; benchmarks?:string[]; fixed_instruments?:boolean; parameters?:Record<string, Field> }

function savedValue(field: Field, saved: unknown) {
  if (field.editable === false) return undefined
  if (field.type === 'string' || field.type === 'boolean') return typeof saved === field.type ? saved : undefined
  if (typeof saved !== 'number' || !Number.isFinite(saved) || field.type === 'integer' && !Number.isInteger(saved)
    || field.min !== undefined && saved < field.min || field.max !== undefined && saved > field.max) return undefined
  return saved
}

function RunFields({ item, backtest = false, research }: {item:Choice; backtest?:boolean; research?: ResearchParameters}) {
  const fields = Object.entries(item.parameters ?? {})
  const missing = research ? fields.filter(([key, field]) => field.editable !== false && savedValue(field, research.values[key]) === undefined).map(([, field]) => field.label) : []
  return <>
    {research ? <p>参数取自所选报告。{missing.length ? `请核对当前版本的默认值：${missing.join('、')}。` : ''}
      标的与业绩基准请按本次配置核对。</p> : null}
    {item.entry && <p>启动脚本 <code>{item.entry}</code></p>}
    {backtest && <>
      <label>开始日期<input type="date" name="start" required defaultValue={research?.start ?? item.start} /></label>
      <label>结束日期<input type="date" name="end" required defaultValue={research?.end ?? item.end} /></label>
    </>}
    {item.parameters && <>
      <label>交易标的<input name="instrument" required readOnly={item.fixed_instruments} defaultValue={item.instruments?.join(', ')} /></label>
      <label>业绩基准（多个用逗号分隔）<input name="benchmarks" defaultValue={item.benchmarks?.join(', ')} /></label>
      {fields.map(([key, field]) => {
        const value = savedValue(field, research?.values[key]) ?? field.default
        return <label key={key}>{field.label}
          {field.type === 'boolean' ? <input type="checkbox" name={key} disabled={field.editable === false} defaultChecked={value === true} /> :
            <input name={key} type={field.type === 'string' ? 'text' : 'number'} step={field.type === 'integer' ? 1 : 'any'}
              required min={field.min} max={field.max} disabled={field.editable === false} defaultValue={String(value)} />}
        </label>
      })}
      {backtest && item.engine === 'cta' && <>
        <label>模拟滑点<input name="slippage" type="number" min="0" step="1" defaultValue="0" required /></label>
        <label>滑点单位<select name="slippageUnit"><option value="ticks">跳</option><option value="bps">万分比</option></select></label>
      </>}
    </>}
  </>
}

function formOptions(item:Choice, data:FormData) {
  if (!item.parameters) return {}
  const parameters = Object.fromEntries(Object.entries(item.parameters).map(([key, field]) => {
    if (field.editable === false) return [key, field.default]
    const raw = data.get(key)
    return [key, field.type === 'boolean' ? raw === 'on' : field.type === 'string' ? raw : Number(raw)]
  }))
  return {instruments:String(data.get('instrument')).split(/[,，]/).map(s => s.trim()),
    benchmarks:String(data.get('benchmarks') ?? '').split(/[,，]/).map(s => s.trim()).filter(Boolean), parameters,
    ...(data.has('slippage') ? {slippage:{value:Number(data.get('slippage')), unit:data.get('slippageUnit')}} : {})}
}

type SelectedStrategy = StrategyDefinition & { historyOnly?: boolean }
const taskStates = {
  accepted: '已受理', running: '运行中', publishing: '正在发布结果', completed: '已完成',
  failed: '失败', cancelling: '正在取消', cancelled: '已取消', unknown: '待核实',
} as const
type JobState = keyof typeof taskStates
type Job = { key: string; state: JobState; run_id?: string | null; message?: string; strategy?: string; strategy_version?: string }
type Operation = {
  operation_id: string; action: 'start' | 'stop'; group_id: string; run_id?: string | null
  state: 'accepted' | 'running' | 'succeeded' | 'failed' | 'unknown'; message?: string
}
type Preview = {
  preview_id: string; expires_at: string; group_id: string; strategy: string; version: string | null
  configuration_version: number | string | null; entry: string; instruments: string[]; benchmarks: string[]
  parameters: Record<string, unknown>; parameter_differences?: Record<string, unknown>
  preflight?: { target?: { binding_id?: string; account_environment?: string; view_relation?: 'same' | 'different' | 'unknown' }; execution_mode?: ExecutionMode; blocking_reasons?: string[] }
  blockers: string[]
}
type ControlAccess = {
  enabled: boolean; start_enabled?: boolean; stop_enabled?: boolean; group_id?: string | null
  strategies?: Choice[]; current_run?: CurrentRun | null
}

class ActionRequestError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(method === 'GET' ? 8000 : 15_000)
  const response = await fetch('/v1/ui/' + path, {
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
  return <dl className="run-summary-values">{Object.entries(values).map(([label, value]) => <div key={label}>
    <dt>{label}</dt><dd>{value == null ? '未知' : typeof value === 'object' ? JSON.stringify(value) : String(value)}</dd>
  </div>)}</dl>
}

function taskIsTerminal(state?: JobState) {
  return state === 'completed' || state === 'failed' || state === 'cancelled'
}

const backtestSources = {
  sample_csv: '本地示例行情', wt_local: 'WT 本地行情', wt_local_with_qmt: 'WT 本地行情（QMT 补齐）', qmt_proxy: 'QMT 代理',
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

function BacktestParameters({ preview, research }: { preview: BacktestPreview; research?: ResearchParameters }) {
  const { item, body } = preview
  const fields = Object.entries(body.parameters ?? {}).filter(([key, value]) => !research || value !== research.values[key])
  if (!fields.length) return research ? <p>参数与报告一致。</p> : null
  return <dl className="run-summary-values">{fields.map(([key, value]) => <div key={key}>
    <dt>{item.parameters?.[key]?.label ?? key}</dt>
    <dd>{research ? `报告 ${backtestValue(key, research.values[key])} → 本次 ` : ''}{backtestValue(key, value)}</dd>
  </div>)}</dl>
}

export function BacktestLauncher({ selectedStrategy, research }: { selectedStrategy?: SelectedStrategy; research?: ResearchParameters }) {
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
    refetchInterval: q => taskIsTerminal(q.state.data?.state) ? false : 1000 })
  const tasks = useQuery({ queryKey: ['backtest-tasks', filter], enabled: Boolean(permissions) && !job,
    queryFn: ({ signal }) => request<Job[]>('backtest-tasks' + (filter ? '?' + new URLSearchParams({ state: filter }) : ''), 'GET', undefined, signal),
    retry: false, refetchInterval: 5000 })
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
  const reused = research?.strategy === selectionKey ? research : undefined
  const visiblePreview = preview?.strategy === selectionKey ? preview : undefined
  const marketMode = visiblePreview?.item.market_data?.mode
  const slippage = visiblePreview?.body.slippage
  const selected = allowedChoice(choices.data, selectedStrategy)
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
      void client.invalidateQueries({ queryKey: ['backtest-tasks'] })
    } catch (e) {
      if (!(e instanceof ActionRequestError) || e.status >= 500) {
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
    <p role="status">{status.isError ? '回测状态待核实' : status.data ? taskStates[status.data.state] : '正在查询回测进度…'}</p>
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
      <ParameterList values={{ 开始日期: visiblePreview.body.start, 结束日期: visiblePreview.body.end,
        ...(visiblePreview.item.entry ? { 启动脚本: visiblePreview.item.entry } : {}),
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
      <button type="button" onClick={() => { setForm(false); setError('') }}>取消新建回测</button>
      {choices.isPending ? <p role="status">正在核对所选回测版本…</p> : null}
      {choices.isSuccess && !selected ? <p role="status">所选策略版本没有可用回测入口。</p> : null}
      {selected?.unavailable || choices.isError ? <p role="alert">{selected?.unavailable ?? choices.error?.message}</p> : null}
    </form> : <button onClick={() => setForm(true)} disabled={!allowed || !selectedStrategy || selectedStrategy.historyOnly}
      title={permissions?.backtest.reason ?? undefined}>新建回测</button>}
    {error ? <p role="alert">{error}</p> : null}
    {permissions ? <section className="surface-card run-summary" aria-label="回测任务列表">
      <div className="run-actions"><h2>回测任务</h2><label>状态<select value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="">全部</option>{Object.entries(taskStates).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label></div>
      {tasks.isError ? <p role="status">回测任务暂无法读取。<button onClick={() => void tasks.refetch()}>重新读取任务</button></p>
        : Array.isArray(tasks.data) ? tasks.data.length ? <ul className="backtest-task-list">{tasks.data.map(task => <li key={task.key}>
          <Link to={'/backtests?' + new URLSearchParams({ job: task.key, ...(selectionKey ? { strategy: selectionKey } : {}) })}>
            {task.strategy ? `${task.strategy} · ` : ''}{taskStates[task.state]} · {task.key.slice(0, 8)}
          </Link>{task.message ? <small>{task.message}</small> : null}
        </li>)}</ul> : <p>当前筛选下暂无任务。</p> : <p role="status">正在读取任务…</p>}
    </section> : null}
  </>
}

const operationStorageKey = 'guanheng.strategy.operation'
let tabId: string | undefined
function readOperation() {
  try { return sessionStorage.getItem(operationStorageKey) ?? undefined } catch { return undefined }
}
function keepOperation(key?: string) {
  try { if (key) sessionStorage.setItem(operationStorageKey, key); else sessionStorage.removeItem(operationStorageKey) }
  catch { /* 当前页面仍可按原操作编号核对。 */ }
}
const operationStates = { accepted: '已接收', running: '执行中', succeeded: '已核实完成', failed: '失败', unknown: '待核实' } as const

export function GroupControl({ group, currentRun, selectedStrategy, refresh }: {
  group?: string; currentRun?: CurrentRun | null; selectedStrategy?: SelectedStrategy; refresh: () => void
}) {
  const { permissions, account, onlineResearch } = useWorkspaceAccess()
  const access = useQuery({ queryKey: ['strategy-control'],
    queryFn: ({ signal }) => request<ControlAccess>('strategy-control', 'GET', undefined, signal), retry: false,
    refetchInterval: 5000 })
  const [busy, setBusy] = useState(false)
  const inFlight = useRef(false)
  const [message, setMessage] = useState('')
  const [operationId, setOperationId] = useState(readOperation)
  const [pending, setPending] = useState<{ selection: string | undefined; preview: Preview }>()
  const [stoppingRun, setStoppingRun] = useState<string>()
  const [reuse, setReuse] = useState(false)
  const [expired, setExpired] = useState<string>()
  const client = useQueryClient()
  const operation = useQuery({ queryKey: ['strategy-operation', operationId], enabled: Boolean(operationId),
    queryFn: ({ signal }) => request<Operation>('strategy-control/operations/' + encodeURIComponent(operationId!), 'GET', undefined, signal),
    refetchInterval: q => q.state.data?.state === 'succeeded' || q.state.data?.state === 'failed' ? false : 1000, retry: false })
  const terminal = operation.data?.state === 'succeeded' || operation.data?.state === 'failed'
  useEffect(() => {
    if (operationId && terminal) {
      keepOperation(undefined)
      void client.invalidateQueries({ queryKey: ['independent-operations'] })
      void client.invalidateQueries({ queryKey: ['strategy-control'] })
    }
  }, [client, operationId, terminal])
  const selection = selectedStrategy && strategyKey(selectedStrategy)
  const research = onlineResearch?.strategy === selection ? onlineResearch : undefined
  const preview = pending?.selection === selection ? pending?.preview : undefined
  useEffect(() => {
    if (!preview) return
    const timer = window.setTimeout(() => setExpired(preview.preview_id), Math.max(0, Date.parse(preview.expires_at) - Date.now()))
    return () => window.clearTimeout(timer)
  }, [preview])
  const selected = allowedChoice(access.data?.strategies, selectedStrategy)
  const run = currentRun ?? (access.isError ? undefined : access.data?.current_run)
  const bound = run?.group_id ?? access.data?.group_id ?? group
  const stopped = run?.state === 'stopped' || run?.state === 'unregistered'
  const runId = run?.run_id
  const canReuse = run?.state === 'stopped' && Boolean(run.settings)
  const watchOperation = Boolean(operationId) && !terminal
  const allowed = permissions?.strategy.enabled !== false && access.isSuccess
  const canStart = allowed && Boolean(access.data?.start_enabled && stopped && bound && !watchOperation)
  const unresolvedStart = operation.data?.action === 'start' && operation.data.state === 'unknown'
  const canStop = permissions?.strategy.enabled !== false
    && Boolean(access.data?.stop_enabled && runId && !stopped && run?.state !== 'stopping' && bound && (!watchOperation || unresolvedStart))
  const startChoice = reuse && canReuse ? undefined : selected
  const expiry = preview && (!Number.isFinite(Date.parse(preview.expires_at)) || expired === preview.preview_id || Date.now() >= Date.parse(preview.expires_at))
  const blockers = preview ? [...new Set([...(preview.blockers ?? []), ...(preview.preflight?.blocking_reasons ?? [])])] : []
  const mode = preview?.preflight?.execution_mode
  const target = preview?.preflight?.target
  const environment = target?.account_environment === 'simulation' ? '仿真' : target?.account_environment === 'live' ? '实盘' : target?.account_environment || undefined

  function setWorking(next: boolean) { inFlight.current = next; setBusy(next) }
  async function prepare(data: FormData) {
    if (inFlight.current || !canStart || !bound || (!startChoice && !(reuse && canReuse))) return
    tabId ??= crypto.randomUUID()
    const body = { group_id: bound, tab_id: tabId,
      ...(startChoice ? { strategy: startChoice.id, version: startChoice.strategy_version ?? undefined, ...formOptions(startChoice, data) } : {}) }
    setWorking(true)
    setMessage('')
    try { setPending({ selection, preview: await request<Preview>('strategy-control/preview', 'POST', body) }) }
    catch (e) { setMessage(e instanceof ActionRequestError ? e.message : '策略预览暂不可用，请重新预览。') }
    finally { setWorking(false) }
  }
  async function submit(action: 'start' | 'stop') {
    if (!bound || inFlight.current) return
    if (action === 'start' && (!canStart || !preview || preview.group_id !== bound || expiry || Date.now() >= Date.parse(preview.expires_at)
      || blockers.length || !mode || !tabId)) return
    if (action === 'stop' && (!canStop || !runId || stoppingRun !== runId)) return
    const operation_id = crypto.randomUUID()
    const body = { operation_id, action, group_id: bound, ...(action === 'start' ? { preview_id: preview!.preview_id, tab_id: tabId } : { run_id: runId }) }
    setWorking(true)
    setMessage('')
    keepOperation(operation_id)
    try {
      const result = await request<Operation>('strategy-control', 'POST', body)
      client.setQueryData(['strategy-operation', operation_id], result)
      setOperationId(operation_id)
    } catch (e) {
      if (e instanceof ActionRequestError && e.status < 500) { setMessage(e.message); keepOperation(undefined) }
      else { setOperationId(operation_id); setMessage('提交结果待核实，正在查询原操作。') }
    } finally {
      setWorking(false)
      setPending(undefined)
      setStoppingRun(undefined)
      void access.refetch()
      refresh()
    }
  }

  return <section className="surface-card run-summary" aria-label="策略组控制">
    <h2>在线策略组</h2>
    <p role="status">{runLabel(run)}{run?.observed_at ? <small> · {absoluteChinaTime(run.observed_at)}</small> : null}</p>
    {access.isError ? <p role="alert">暂时无法核验策略控制权限。<button onClick={() => void access.refetch()}>重新核实</button></p> : null}
    {!allowed && permissions?.strategy.reason ? <p>{permissions.strategy.reason}</p> : null}
    {access.data?.enabled === false && !canStop ? <p>当前监控配置为只读</p> : null}
    {stopped && access.data?.enabled && access.data.start_enabled === false ? <p>当前未开放新启动。 <Link to="/operations">查看系统状态</Link></p> : null}
    {operationId ? <div className="run-operation-status" role="status">
      {operation.isError ? '原操作结果待核实' : operation.data ? `${operation.data.action === 'start' ? '启动' : '停止'} · ${operationStates[operation.data.state]}` : '正在查询操作状态…'}
      {operation.data?.message ? <p>{operation.data.message}</p> : null}
      {operation.isError ? <button onClick={() => void operation.refetch()}>核对原操作</button> : null}
    </div> : null}
    {message ? <p role="alert">{message}</p> : null}
    {preview && !watchOperation ? <section className="run-confirmation" aria-label="策略启动预览">
      <h3>确认启动参数</h3>
      {target?.view_relation === 'different' && <p role="alert">执行账户与当前查看账户不同。请核对执行账户绑定和交易路由。</p>}
      {target?.view_relation === 'unknown' && <p>暂时无法核实查看账户与执行账户是否一致。</p>}
      {mode === 'qmt_counter' && <p role="alert">柜台环境来自配对配置，尚未由券商核实。此策略可能发送真实委托。</p>}
      <ParameterList values={{ 策略: preview.strategy, 版本: preview.version, 启动脚本: preview.entry, 配置版本: preview.configuration_version,
        交易标的: preview.instruments?.join('、'), 业绩基准: preview.benchmarks?.join('、') || '无',
        执行方式: mode && executionModeNames[mode], 执行账户绑定: target?.binding_id || undefined, 执行环境: environment,
        查看账户: account?.label, ...preview.parameters }} />
      {preview.parameter_differences && Object.keys(preview.parameter_differences).length ? <details><summary>参数差异</summary>
        <ParameterList values={preview.parameter_differences} /></details> : null}
      {blockers.length ? <ul role="alert">{blockers.map(blocker => <li key={blocker}>{blocker}</li>)}</ul> : null}
      <p>{expiry ? '预览已过期，请重新预览。' : `确认有效至 ${absoluteChinaTime(preview.expires_at)}`}</p>
      <div className="run-actions"><button disabled={busy || !canStart || !!expiry || !!blockers.length || !mode} onClick={() => void submit('start')}>确认启动策略组</button>
        <button disabled={busy} onClick={() => setPending(undefined)}>取消预览</button></div>
    </section> : stoppingRun && stoppingRun === runId ? <section className="run-confirmation" aria-label="确认停止策略组">
      <h3>停止本次运行</h3><p>{runId}</p><p>进程退出后请核对账户未完成委托。 <Link to="/orders?status=working">查看在挂委托</Link></p>
      <div className="run-actions"><button disabled={busy || !canStop} onClick={() => void submit('stop')}>确认停止策略组</button>
        <button disabled={busy} onClick={() => setStoppingRun(undefined)}>继续运行</button></div>
    </section> : canStop ? <button disabled={busy} onClick={() => setStoppingRun(runId ?? undefined)}>停止策略组</button> : null}
      {stopped ? <form className="bt-run-form" hidden={Boolean(preview && !watchOperation)}
        onSubmit={event => { event.preventDefault(); void prepare(new FormData(event.currentTarget)) }}>
        <fieldset disabled={busy || !canStart}><legend>待启动参数</legend>
          {canReuse ? <label><input type="checkbox" checked={reuse} onChange={e => setReuse(e.target.checked)} />复用已有登记</label> : null}
          {startChoice ? <RunFields key={selection + (research?.report ?? '')} item={startChoice} research={research} /> : !reuse && <p>所选策略版本没有可用在线入口。</p>}
        </fieldset>
        <button disabled={busy || !canStart || Boolean(startChoice?.unavailable) || !startChoice && !(reuse && canReuse)}>预览启动</button>
        {startChoice?.unavailable ? <p>{startChoice.unavailable}</p> : null}
      </form> : null}
  </section>
}
