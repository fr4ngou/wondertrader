import { consoleFetch } from '../sessionApi'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'

const labels = { strategy_filters: '策略目标归零', code_filters: '证券目标归零', executer_filters: '禁用执行器' }
type Kind = keyof typeof labels
type Filters = Record<Kind, string[]>
type Snapshot = { options: Filters; selected: Filters; revision: string; editable: boolean }
const readError = '暂无法核实过滤规则，请在观衡所在机器查看。'
const writeError = '保存结果未知，请重新读取过滤器后核实。'

async function request(group: string, body?: Filters & { revision: string }) {
  const response = await consoleFetch('/v1/ui/strategy-control/filters?' + new URLSearchParams({ group_id: group }), {
    method: body ? 'PUT' : 'GET', cache: 'no-store', signal: AbortSignal.timeout(6000),
    headers: body ? { 'Content-Type': 'application/json' } : undefined, body: body ? JSON.stringify(body) : undefined,
  }).catch(() => { throw new Error(body ? writeError : readError) })
  const result = await response.json().catch(() => undefined)
  const detail = result?.detail
  if (!response.ok) throw new Error((typeof detail === 'string' ? detail : detail?.message) || (body ? writeError : readError))
  if (body ? result?.saved !== true : !result || typeof result.revision !== 'string' || typeof result.editable !== 'boolean'
    || Object.keys(labels).some(kind => !Array.isArray(result.selected?.[kind]) || !Array.isArray(result.options?.[kind]))) {
    throw new Error(body ? writeError : readError)
  }
  return result as Snapshot
}

function Form({ group, data, refresh }: { group: string; data: Snapshot; refresh: () => void }) {
  const [selection, change] = useState(data.selected)
  const [accepted, accept] = useState(false)
  const [saving, save] = useState(false)
  const [error, warn] = useState('')
  const kinds = Object.keys(labels) as Kind[]
  const changed = kinds.some(k => selection[k].join(',') !== data.selected[k].join(','))
  return <form className="wt-filter-form" onSubmit={async e => {
    e.preventDefault()
    if (!accepted || !changed || !data.editable || saving) return
    save(true)
    try {
      await request(group, { ...selection, revision: data.revision })
      refresh()
    } catch (reason) {
      warn(reason instanceof Error ? reason.message : '保存结果未知，请重新读取')
    } finally { save(false); accept(false) }
  }}>
    <p>只作用于该组合的 CTA 恢复目录。目标归零可能在下次调仓时触发平仓。禁用执行器不会撤销已有委托，HFT 下单不受这些规则保护。</p>
    {kinds.map(kind => <fieldset key={kind} disabled={!data.editable || saving}>
      <legend>{labels[kind]}</legend>
      {data.options[kind].length === 0 && <small>本次运行未登记</small>}
      {data.options[kind].map(key => <label key={key}>
        <input type="checkbox" checked={selection[kind].includes(key)} onChange={e => {
          const values = selection[kind]
          change({ ...selection, [kind]: e.target.checked ? [...values, key].sort() : values.filter(k => k !== key) })
          accept(false); warn('')
        }} />{key}
      </label>)}
    </fieldset>)}
    {!data.editable && <small>仅可查看。修改前请停组、暂停自动调度并核实控制权限。</small>}
    {changed && data.editable && <div className="strategy-page-actions">
      <label><input type="checkbox" disabled={saving} checked={accepted} onChange={e => accept(e.target.checked)} />
        已核实 {group} 的执行风险</label>
      <button disabled={!accepted || saving}>保存过滤器</button>
    </div>}
    {error && <p role="alert">{error}</p>}
  </form>
}

export default function WtFilters({ group }: { group: string }) {
  const [open, toggle] = useState(false)
  const [saved, mark] = useState(false)
  const [reloadVersion, setReloadVersion] = useState(0)
  const snapshot = useQuery({
    queryKey: ['wt-filters', group], queryFn: () => request(group),
    enabled: open, retry: false, gcTime: 0, refetchOnWindowFocus: false,
  })
  return <details open={open} onToggle={e => toggle(e.currentTarget.open)}>
    <summary>CTA 交易过滤器</summary>
    {open && <>
      {snapshot.isFetching ? <p>正在核对规则…</p>
        : snapshot.isError ? <p role="status">{snapshot.error.message}</p>
        : snapshot.data && <Form key={`${snapshot.data.revision}:${reloadVersion}`} group={group} data={snapshot.data}
          refresh={() => { mark(true); void snapshot.refetch() }} />}
      {saved && !snapshot.isFetching && !snapshot.isError && <p role="status">规则已保存。下次以此恢复目录启动 CTA 时加载。</p>}
      <button disabled={snapshot.isFetching} onClick={() => {
        mark(false)
        setReloadVersion(version => version + 1)
        void snapshot.refetch()
      }}>重新读取过滤器</button>
    </>}
  </details>
}
