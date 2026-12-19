import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { type Action, change, read } from './api'

const states = {
  queued: '已排队，等待采集器处理', running: '正在同步', paused: '已暂停，等待继续同步',
  cancelled: '已停止', completed: '已完成', partial: '部分待补', failed: '执行失败',
}
type Job = {
  id: string; state?: keyof typeof states; stop_requested?: boolean; start: number; end: number; symbol_count: number
  total: number; checked: number; failed: number; suspended_count?: number; no_data_count?: number
  failures: string[]; error_counts?: Record<string, number>; reason?: string
  retained_on_empty_count?: number; retained_on_empty?: string[]
}

export function ArchiveRange({ act, disabled }: { act: Action; disabled: boolean }) {
  const [all, setAll] = useState(false)
  const query = useQuery({
    queryKey: ['management', 'archive-range'], retry: false, gcTime: 0,
    queryFn: ({ signal }) => read<Job>('collection/range', signal),
    refetchInterval: 5000,
  })
  const job = query.data
  const busy = job?.state && ['queued', 'running', 'paused'].includes(job.state)
  const stateLabel = job?.state ? (busy && job.stop_requested ? '已提交停止请求，等待当前查询返回' : states[job.state]) : ''
  return <section className="surface-card">
    <h2>区间补数</h2>
    <p className="mgmt-note">按上海交易日同步不复权 K 线，含起止日。交易日 09:00 暂停，盘后归档优先。休市日全天可补历史。</p>
    <form className="mgmt-form" onSubmit={event => {
      event.preventDefault()
      const data = new FormData(event.currentTarget)
      const date = (key: string) => Number(String(data.get(key)).replaceAll('-', ''))
      const start = date('start')
      const end = date('end')
      const symbols = all ? [] : String(data.get('symbols')).trim().toUpperCase().split(/[,，\s]+/).filter(Boolean)
      const periods = data.getAll('period')
      const overwrite = data.has('overwrite')
      if (!periods.length || start > end || (!all && !symbols.length)) {
        act(async () => {
          if (!periods.length) throw new Error('请至少选择一个周期')
          if (start > end) throw new Error('开始交易日不能晚于结束交易日')
          throw new Error('请输入沪深股票或 ETF 代码，例如 510300.SH')
        })
        return
      }
      if ((overwrite || all) && !window.confirm(
        `确认同步 ${start} 至 ${end}，${all ? '最近采集清单全部证券' : symbols.join('、')}？` +
        (overwrite ? '将替换所选周期中来源完整的当日记录。' : '仅补缺失记录。'))) return
      act(async () => {
        await change('collection/range', { start, end, symbols, periods, overwrite, latest_manifest: all })
        await query.refetch()
        return '区间补数已登记。'
      })
    }}>
      <div className="mgmt-fields">
        <label>开始交易日<input type="date" name="start" required /></label>
        <label>结束交易日<input type="date" name="end" required /></label>
        <label>证券代码<input name="symbols" placeholder="510300.SH,000001.SZ" disabled={all} required={!all} /></label>
      </div>
      <div>
        <label className="mgmt-check"><input type="checkbox" checked={all} onChange={e => setAll(e.target.checked)} />最近采集清单全部证券</label>
        {Object.entries({ m1: '1 分钟', m5: '5 分钟', d1: '日线' }).map(([period, title]) =>
          <label className="mgmt-check" key={period}><input name="period" type="checkbox" value={period} defaultChecked />{title}</label>)}
        <label className="mgmt-check"><input name="overwrite" type="checkbox" />覆盖已有数据</label>
      </div>
      <div className="mgmt-actions">
        <button disabled={disabled || !!busy || !query.isSuccess}>开始补数</button>
        {busy && job && <button type="button" disabled={disabled || !!job.stop_requested} onClick={() => act(async () => {
          await change('collection/range/stop', { id: job.id })
          await query.refetch()
          return '已申请停止区间补数，保留已写入的数据。'
        })}>停止区间任务</button>}
      </div>
    </form>
    {query.isError ? <p role="alert">暂时无法读取区间任务。</p> : job?.state && <>
      <p>{job.start} – {job.end} · {job.symbol_count} 只 · {stateLabel} · 已检查 {job.checked} / {job.total} 项 · 停牌 {job.suspended_count ?? 0} 项 · 无数据 {job.no_data_count ?? 0} 项 · 待补 {job.failed} 项</p>
      {job.reason && <p role="alert">{job.reason}</p>}
      {Object.entries(job.error_counts ?? {}).map(([code, count]) =>
        <p key={code}>{code === 'source_incomplete' ? '来源数据不完整' : code} · {count} 项</p>)}
      {!!job.failures.length && <details><summary>待补示例（最多 20 项）</summary>
        {job.failures.map(item => <p key={item}>{item}</p>)}</details>}
      {!!job.retained_on_empty_count && <details>
        <summary>QMT 返回空，保留旧数据 {job.retained_on_empty_count.toLocaleString('zh-CN')} 项</summary>
        {job.retained_on_empty?.map(item => <p key={item}>{item}</p>)}
      </details>}
    </>}
  </section>
}
