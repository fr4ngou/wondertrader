import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { fetchReadJson } from '../api'
import { absoluteChinaTime } from '../components/RelativeTime'
import WtFilters from './WtFilters'
import './strategy-catalog.css'

const views = {
  portfolio: ['positions', 'trades', 'rounds', 'funds', 'performance', 'logs'],
  strategy: ['positions', 'signals', 'trades', 'rounds', 'funds'],
  channel: ['positions', 'orders', 'trades', 'funds'],
}
type Scope = keyof typeof views
const scopes: Record<Scope, string> = { portfolio: '组合', strategy: '策略', channel: '交易通道' }
const titles: Record<string, string> = {
  positions: '持仓', trades: '成交', rounds: '开平仓回合', funds: '资金与盈亏',
  signals: '目标信号', orders: '委托', performance: '品种盈亏', logs: '运行日志',
}
const columns: Record<string, string> = {
  date: '交易日', time: '时间', gentime: '信号时间', code: '证券', currency: '币种', target: '目标数量',
  sigprice: '信号价', side: '方向', long: '方向', direction: '方向', direct: '方向', action: '操作',
  offset: '开平', volume: '数量', price: '价格', opentime: '开仓时间', openprice: '开仓价',
  closetime: '平仓时间', closeprice: '平仓价', qty: '平仓数量', profit: '盈亏', maxprofit: '最大浮盈',
  maxloss: '最大浮亏', newvol: '今仓', newavail: '今仓可用', prevol: '昨仓', preavail: '昨仓可用',
  total: '委托量', traded: '成交量', canceled: '已撤', localid: '本地编号', orderid: '委托号', tradeid: '成交号',
  prebalance: '期初余额', balance: '余额', dynbalance: '累计净盈亏', closeprofit: '平仓盈亏',
  dynprofit: '浮动盈亏', fee: '费用', available: '可用', margin: '保证金', deposit: '入金', withdraw: '出金',
}
type Row = Record<string, string | number | boolean>
type Snapshot = {
  groups: string[]; group_id: string; strategies: string[]; channels: string[]; member: string
  local_channel?: boolean; running?: boolean | null; revision?: string; state: string; rows: Row[]; total: number
  watch?: { guard: boolean | null; active: boolean; week: string; tasks: { time: number; action: number }[] }
}
const reasons: Record<string, string> = {
  empty: '尚无可查看的组合。首次启动时，观衡会自动登记受管组合。',
  missing: '当前组合不在可见范围内，请重新选择。',
  pending: '正在核对组合登记与恢复目录，确认后自动读取。',
  no_member: '此组合尚未发布成员记录。',
  member_missing: '成员已变更，请重新选择。',
  unavailable: '这项记录暂不可读，请核对 WT 输出或查看服务日志。',
}
function format(key: string, value: Row[string]) {
  if (value == null || value === '') return '—'
  if (key === 'long' && typeof value === 'boolean') return value ? '多' : '空'
  if (key === 'side') return value === 'long' ? '多' : '空'
  if (typeof value === 'boolean') return value ? '是' : '否'
  const s = String(value)
  if ((key === 'date' || key.endsWith('time')) && /^\d{8}(\d{4}(\d{2}(\d{3})?)?)?$/.test(s))
    return s.slice(0,4)+'-'+s.slice(4,6)+'-'+s.slice(6,8)+(s.length > 8 ? ' '+s.slice(8,10)+':'+s.slice(10,12) : '')
      +(s.length > 12 ? ':'+s.slice(12,14) : '')+(s.length > 14 ? '.'+s.slice(14) : '')
  return s
}

function Records({ data, panel, scope }: { data: Snapshot; panel: string; scope: Scope }) {
  if (data.state !== 'ready') return <p role="status">{reasons[data.state] ?? '暂不可读'}</p>
  if (!data.rows.length) return <p>WT 暂未返回{titles[panel]}记录。</p>
  if (panel === 'logs') return <>
    <small>组合 Runner 最近 100 行 · 仅限本机查看</small>
    <pre className="wt-runner-log">{data.rows.map(row => row.message).join('\n')}</pre>
  </>
  const keys = Object.keys(columns).filter(k => data.rows.some(row => k in row))
  const history = ['orders', 'signals', 'trades', 'rounds', 'funds'].includes(panel)
  const rows = history ? [...data.rows].reverse() : data.rows
  return <>
    {panel === 'funds' && scope === 'strategy' && <p>策略净盈亏不含初始本金，可用资金请核对交易通道。</p>}
    {['trades', 'signals', 'orders', 'rounds'].includes(panel) ? <small>最近记录，最多显示 200 条</small>
      : data.total > rows.length && <small>显示 {rows.length} / {data.total} 条</small>}
    <div className="reader-table-scroll"><table className="reader-table" aria-label={scopes[scope] + titles[panel]}>
      <thead><tr>{keys.map(k => <th key={k}>{columns[k]}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>{keys.map(k => <td key={k}>{format(k, row[k])}</td>)}</tr>)}</tbody>
    </table></div>
  </>
}

function Watch({ watch }: { watch: NonNullable<Snapshot['watch']> }) {
  const days = [...watch.week].map((on, i) => on === '1' ? '日一二三四五六'[i] : '').join('')
  return <details>
    <summary>守护与调度 · {watch.guard === null ? '未登记' : watch.guard ? '已开启守护' : '未开启守护'}</summary>
    <p>{watch.active && watch.tasks.length && days
      ? '每周' + days + ' · ' + watch.tasks.map(t => {
        const time = String(t.time).padStart(4, '0')
        return time.slice(0, 2) + ':' + time.slice(2) + ' ' + ['启动', '停止', '重启'][t.action]
      }).join('、') : '未发现已启用的定时任务'}</p>
  </details>
}

function useChannelStream(data: Snapshot | undefined, panel: string, cacheKey: string, bound?: string, runId?: string) {
  const client = useQueryClient()
  const [state, set] = useState<'waiting' | 'live' | 'offline'>('waiting')
  const group = data?.group_id, member = data?.member, revision = data?.revision
  const available = data?.local_channel && data.state === 'ready' && (panel === 'orders' || panel === 'trades')
  useEffect(() => {
    set('waiting')
    if (!available || !group || !member || !revision || typeof EventSource === 'undefined') return
    const queryKey = ['wt-monitor', bound, runId, cacheKey]
    const params = new URLSearchParams({ group_id: group, member, revision, panel })
    let active = true
    const source = new EventSource('/v1/ui/native-wt/channel-stream?' + params)
    function retry() {
      if (!active) return
      set('offline')
      void client.invalidateQueries({ queryKey })
    }
    source.addEventListener('reset', retry)
    source.onerror = retry
    source.onmessage = event => {
      if (!active) return
      try {
        const next = JSON.parse(event.data) as Snapshot
        if (next.revision !== revision || next.group_id !== group || next.member !== member ||
          next.state !== 'ready' || !Array.isArray(next.rows)) return retry()
        client.setQueryData<Snapshot>(queryKey, old => old?.revision === revision ? next : old)
        set('live')
      } catch { retry() }
    }
    return () => { active = false; source.close() }
  }, [available, bound, cacheKey, client, group, member, panel, revision, runId])
  return available && state !== 'waiting' ? <small role="status">{state === 'live'
    ? '通道推送已连接 · 每秒核对原生回报' : '推送中断，正在重连并定时核对'}</small> : null
}

export default function WtMonitor({ runId, bound, initialGroup }: { runId?: string; bound?: string; initialGroup?: string }) {
  const [group, setGroup] = useState(initialGroup || bound || '')
  const [scope, setScope] = useState<Scope>('portfolio')
  const [member, setMember] = useState('')
  const [panel, setPanel] = useState('positions')
  const params = new URLSearchParams({ scope, panel, group_id: group, member })
  const query = useQuery({
    queryKey: ['wt-monitor', bound, runId, params.toString()], retry: false, gcTime: 0, refetchInterval: 10000,
    queryFn: ({ signal }) => fetchReadJson<Snapshot>('/v1/ui/native-wt/monitor?' + params, 'WT 组合监控', signal),
  })
  const data = query.isError ? undefined : query.data
  const stream = useChannelStream(data, panel, params.toString(), bound, runId)
  const names = scope === 'strategy' ? data?.strategies : data?.channels
  return <section className="surface-card run-summary wt-monitor" aria-label="WT 组合监控">
    <header className="page-heading">
      <h2>组合监控</h2>
      <div className="strategy-page-actions">
        {data && <small>读取于 {absoluteChinaTime(new Date(query.dataUpdatedAt).toISOString())}</small>}
        <button onClick={() => void query.refetch()}>刷新监控</button>
      </div>
    </header>
    {query.isError && <p role="alert">WT 监控不可用，请检查策略服务和登录配置。</p>}
    {query.isPending && <p role="status">正在读取组合…</p>}
    {data && data.state !== 'empty' && <div className="strategy-page-actions">
      <label>查看组合 <select value={data.group_id} onChange={e => { setGroup(e.target.value); setMember('') }}>
        {data.state === 'missing' && <option value={group} disabled>请选择组合</option>}
        {data.groups.map(g => <option key={g}>{g}</option>)}
      </select></label>
      {data.state !== 'missing' && <>
        <strong>{data.running == null ? '进程未监测' : data.running ? '运行中' : '已停止'}</strong>
        <span>{data.group_id === bound ? '受管组合' : '仅查看，启停对象不变'}</span>
      </>}
      {data.watch && <Watch watch={data.watch} />}
    </div>}
    <div className="strategy-page-actions">
      <div className="strategy-view-tabs" role="group" aria-label="监控范围">
        {(Object.keys(scopes) as Scope[]).map(k => <button key={k} aria-pressed={scope === k}
          onClick={() => { setScope(k); setMember(''); setPanel('positions') }}>{scopes[k]}</button>)}
      </div>
      {scope !== 'portfolio' && names?.length && data ? <label>{scopes[scope]}名称
        <select value={data.member} onChange={e => setMember(e.target.value)}>
          {!data.member && <option value="" disabled>请选择成员</option>}
          {names.map(n => <option key={n}>{n}</option>)}
        </select></label> : null}
    </div>
    <div className="strategy-view-tabs" role="group" aria-label="监控数据">
      {views[scope].map(k => <button key={k} aria-pressed={panel === k} onClick={() => setPanel(k)}>{titles[k]}</button>)}
    </div>
    {stream}
    {data && <Records data={data} panel={panel} scope={scope} key={data.revision} />}
    {data?.revision && data.group_id === bound && !['missing', 'pending'].includes(data.state) &&
      <WtFilters key={'filters-' + data.revision} group={data.group_id} />}
    <footer className="strategy-page-actions">
      <small>按 WT 恢复目录展示，可能包含历次运行。成交请与账户记录核对。</small>
      <Link to="/management?tab=wt_monitor">WT 策略服务</Link>
      <Link to="/management?tab=logs&service=wt_monitor">WT 服务日志</Link>
    </footer>
  </section>
}
