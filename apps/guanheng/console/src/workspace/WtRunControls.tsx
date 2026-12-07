import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'

type Field = { label: string; type: 'integer' | 'number' | 'boolean' | 'string'; default: string | number | boolean; editable?: boolean; min?: number; max?: number }
type Choice = { id: string; name: string; unavailable: string | null; engine?: string; entry?: string; start?:string; end?:string; instruments?:string[]; benchmarks?:string[]; fixed_instruments?:boolean; parameters?:Record<string, Field> }

function RunFields({ item, backtest = false }: {item:Choice; backtest?:boolean}) {
  return <>
    {item.entry && <p>启动脚本 <code>{item.entry}</code></p>}
    {backtest && <>
      <label>开始日期<input type="date" name="start" required defaultValue={item.start} /></label>
      <label>结束日期<input type="date" name="end" required defaultValue={item.end} /></label>
    </>}
    {item.parameters && <>
      <label>交易标的<input name="instrument" required readOnly={item.fixed_instruments} defaultValue={item.instruments?.join(', ')} /></label>
      <label>业绩基准（多个用逗号分隔）<input name="benchmarks" defaultValue={item.benchmarks?.join(', ')} /></label>
      {Object.entries(item.parameters).map(([key, field]) => <label key={key}>{field.label}
        {field.type === 'boolean' ? <input type="checkbox" name={key} disabled={field.editable === false} defaultChecked={field.default === true} /> :
          <input name={key} type={field.type === 'string' ? 'text' : 'number'} step={field.type === 'integer' ? 1 : 'any'}
            required min={field.min} max={field.max} disabled={field.editable === false} defaultValue={String(field.default)} />}
      </label>)}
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
type Job = { state: 'running' | 'completed' | 'failed' | 'unknown'; run_id?: string; message?: string }

async function request<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch('/v1/ui/' + path, {
    method, cache: 'no-store', headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const result = await response.json()
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '观衡请求失败')
  return result
}

export function BacktestLauncher() {
  const [params, setParams] = useSearchParams()
  const job = params.get('job')
  const [form, setForm] = useState(false)
  const [strategy, setStrategy] = useState('dual_thrust_etf')
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const client = useQueryClient()
  const choices = useQuery({ queryKey: ['backtest-runners'], queryFn: () => request<Choice[]>('backtest-jobs'),
    enabled: form, retry: false })
  const status = useQuery({ queryKey: ['backtest-job', job], enabled: Boolean(job),
    queryFn: () => request<Job>('backtest-jobs/' + job), retry: false,
    refetchInterval: q => q.state.data?.state === 'completed' || q.state.data?.state === 'failed' ? false : 1000 })
  const result = status.data?.run_id
  useEffect(() => {
    if (!job || !result) return
    let active = true
    void client.invalidateQueries({ queryKey: ['native-backtest-archive-summaries'] }).then(() => {
      if (active) setParams({ run: result }, { replace: true })
    })
    return () => { active = false }
  }, [job, result, client, setParams])

  async function launch(data:FormData) {
    if (!selected) return
    const start = String(data.get("start")), end = String(data.get("end"))
    if (end < start) { setError("结束日期早于开始日期"); return }
    const key = crypto.randomUUID()
    setSending(true)
    setError('')
    try {
      await request('backtest-jobs/' + key, 'PUT', {strategy, start, end, ...formOptions(selected, data)})
      setForm(false)
      setParams({job:key})
    } catch (e) {
      if (e instanceof TypeError) setParams({job:key})
      setError(e instanceof Error ? e.message : '未能提交回测')
    } finally { setSending(false) }
  }
  if (job) return <div role="status">
    {status.isError ? status.error.message : status.data?.message ?? (result ? '正在打开报告…' : '正在查询回测进度…')}
    {status.data?.state === 'failed' && <code> .jobs/{job.replaceAll('-', '')}/run.log </code>}
    <button onClick={() => setParams({})}>返回回测列表</button>
  </div>
  if (!form) return <button onClick={() => setForm(true)}>新建回测</button>
  const selected = choices.data?.find(item => item.id === strategy)
  return <form className="bt-run-form" onSubmit={e => { e.preventDefault(); void launch(new FormData(e.currentTarget)) }}>
    <label>回测策略<select value={strategy} onChange={e => {setStrategy(e.target.value); setError('')}}>
      {choices.data?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </select></label>
    {selected && <RunFields key={selected.id} item={selected} backtest />}
    <button disabled={sending || !selected || Boolean(selected.unavailable)}>运行回测</button>
    <button type="button" disabled={sending} onClick={() => setForm(false)}>取消</button>
    {(error || selected?.unavailable || choices.error) && <span role="alert">{error || selected?.unavailable || choices.error?.message}</span>}
  </form>
}

export function GroupControl({group, running, refresh}: { group?: string; running: boolean | null; refresh: () => void }) {
  const access = useQuery({ queryKey: ['strategy-control'], queryFn: () => request<{enabled:boolean;group_id?:string;strategies?:Choice[]}>('strategy-control'), retry:false })
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [selectedId, setSelectedId] = useState('')
  const selected = access.data?.strategies?.find(s => s.id === selectedId)
  const bound = group || access.data?.group_id
  async function change(data:FormData) {
    if (!bound) return
    const start = !running
    const verb = start ? '启动' : '停止'
    if (!window.confirm('确认' + verb + '策略组「' + bound + '」' + (start && selected ? '的「' + selected.name + '」' : '') + '？操作使用当前配置的交易通道。')) return
    setBusy(true)
    try {
      const options = start && selected ? {strategy:selected.id, ...formOptions(selected, data)} : {}
      await request('strategy-control', 'POST', {group_id:bound, action:start ? 'start' : 'stop', ...options})
      setMessage('已提交' + verb + '请求，请以组合进程状态为准。')
    } catch (e) { setMessage(e instanceof Error ? e.message : '请刷新确认组合状态') }
    finally { refresh(); setBusy(false) }
  }
  return <form className="bt-run-form" onSubmit={e => {e.preventDefault(); void change(new FormData(e.currentTarget))}}>
    {!running && access.data?.enabled && Boolean(access.data.strategies?.length) && <>
      <label>在线策略<select value={selectedId} onChange={e => {setSelectedId(e.target.value); setMessage('')}}>
        <option value="">{running === null ? '选择策略' : '使用已有登记'}</option>
        {access.data.strategies?.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
      </select></label>
      {selected && <RunFields key={selected.id} item={selected} />}
    </>}
    <button disabled={busy || !access.data?.enabled || !bound || (!running && Boolean(selected?.unavailable)) || (running === null && !selected)}>
      {running ? '停止策略组' : '启动策略组'}</button>
    {access.data?.enabled === false && <small> 当前监控配置为只读</small>}
    {!running && selected?.unavailable && <small>{selected.unavailable}</small>}
    {message && <span role="status"> {message}</span>}
  </form>
}
