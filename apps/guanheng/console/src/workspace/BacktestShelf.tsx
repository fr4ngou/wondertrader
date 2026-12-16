import { consoleFetch } from '../sessionApi'
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import type { ArchiveEntry } from './backtestApi'
import { absoluteChinaTime } from '../components/RelativeTime'

type RecordRow = {
  key: string; run_id: string; strategy: string; revision: string
  started_at: string | null; archived_at: string | null; archived: boolean; receipt_sha256: string | null
}
type Selected = RecordRow & { receipt_sha256: string }
type Inventory = { items: RecordRow[]; skipped: number }

const endpoint = '/v1/ui/backtest-shelf'
async function inventory(signal: AbortSignal): Promise<Inventory> {
  const response = await consoleFetch(endpoint, { signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]), cache: 'no-store' })
  const data = await response.json()
  if (!response.ok || !Array.isArray(data?.items)) throw new Error('归档目录读取失败')
  return data
}

export default function BacktestShelf({ entries }: { entries: ArchiveEntry[] }) {
  const [open, setOpen] = useState(false)
  const [stored, setStored] = useState(false)
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<Selected>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const client = useQueryClient()
  const query = useQuery({ queryKey: ['backtest-shelf'], enabled: open, retry: false,
    queryFn: ({ signal }) => inventory(signal) })
  const receipts = new Map(entries.map(item => [item.run_id, item.receipt_sha256]))
  const all = query.data?.items ?? []
  const strategies = [...new Set(all.map(item => item.strategy))]
  const rows = all.filter(item => item.archived === stored && (!filter || item.strategy === filter))
  async function move(item: Selected) {
    setBusy(true)
    setError('')
    setMessage('')
    const { key, run_id, receipt_sha256, revision, archived } = item
    try {
      const response = await consoleFetch(endpoint + '/' + encodeURIComponent(key), {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(15000),
        body: JSON.stringify({ run_id, receipt_sha256, revision, action: archived ? 'restore' : 'archive' }),
      })
      const result = await response.json()
      if (!response.ok) setError(result?.detail?.message ?? '操作未完成，请刷新后重试。')
      else if (result.run_id === run_id && result.archived === !archived)
        setMessage(archived ? '已恢复到原策略的回测列表。' : '报告已移出列表，可在已归档中恢复。')
      else throw new Error('归档结果待核实')
    } catch {
      setError('操作结果待核实，请刷新列表后确认。')
    } finally {
      setSelected(undefined)
      await Promise.all(['backtest-shelf', 'native-backtest-archive-summaries', 'backtest-tasks', 'backtest-job']
        .map(name => client.invalidateQueries({ queryKey: [name] })))
      setBusy(false)
    }
  }

  return <details className="surface-card run-summary" onToggle={event => {
    setOpen(event.currentTarget.open)
    setSelected(undefined)
  }}>
    <summary>归档管理</summary>
    {open && <>
      <p className="bt-muted">仅整理观衡已完成并核验的回测。移出列表后保留原始文件，不释放磁盘空间。</p>
      <div className="run-actions">
        <label>报告范围<select disabled={busy} value={stored ? 'archived' : 'active'} onChange={event => {
          setStored(event.target.value === 'archived'); setSelected(undefined); setMessage('')
        }}><option value="active">可归档</option><option value="archived">已归档</option></select></label>
        <label>策略筛选<select disabled={busy} value={filter} onChange={event => {
          setFilter(event.target.value); setSelected(undefined)
        }}><option value="">全部策略</option>{strategies.map(name => <option key={name}>{name}</option>)}</select></label>
        <button disabled={busy || query.isFetching} onClick={() => {
          setSelected(undefined); setError(''); setMessage(''); void query.refetch()
          void client.invalidateQueries({ queryKey: ['native-backtest-archive-summaries'] })
        }}>刷新归档</button>
      </div>
      {message && <p role="status">{message}</p>}
      {error && <p role="alert">{error}</p>}
      {query.data?.skipped ? <p role="alert">{query.data.skipped} 份回执无法核验，已跳过。</p> : null}
      {query.isError ? <p role="alert">归档目录暂不可用，请刷新归档。</p>
        : query.isPending ? <p role="status">正在核对已完成任务…</p>
          : rows.length ? <ul className="backtest-task-list">{rows.map(item => {
            const digest = item.archived ? item.receipt_sha256 : receipts.get(item.run_id)
            const confirming = selected?.key === item.key && selected.revision === item.revision
              && selected.receipt_sha256 === digest
            const action = item.archived ? '恢复' : '归档'
            return <li key={item.key}>
              <span>{item.strategy} · {item.started_at?.replace('T', ' ')} · {item.run_id.slice(0, 8)}</span>
              {item.archived_at && <small>归档于 {absoluteChinaTime(item.archived_at)}</small>}
              {!digest ? <small>请刷新核对原报告</small> : confirming ?
                <div className="run-actions">
                  <button disabled={busy || query.isFetching} onClick={() => void move(selected)}>确认{action}</button>
                  <button disabled={busy} onClick={() => setSelected(undefined)}>取消</button>
                </div> : <button disabled={busy || query.isFetching} onClick={() => {
                  setSelected({ ...item, receipt_sha256: digest }); setMessage(''); setError('')
                }}>{action}</button>}
            </li>
          })}</ul> : <p>{stored ? '暂无已归档报告。' : '暂无可归档报告。'}</p>}
    </>}
  </details>
}
