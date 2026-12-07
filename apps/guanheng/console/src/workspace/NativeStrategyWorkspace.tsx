import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { GroupControl } from './WtRunControls'
import { Link } from 'react-router-dom'
import { fetchReadJson } from '../api'
import { fetchOperations } from './operationsApi'
import { fetchStrategyCatalog } from './strategyCatalogApi'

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
  const [selection, setSelection] = useState('')
  const operations = useQuery({ queryKey: ['operations'], refetchInterval: tradesOnly ? false : 5000, queryFn: ({ signal }) => fetchOperations(signal), retry: false })
  const definitions = useQuery({ queryKey: ['strategy-catalog'], queryFn: ({ signal }) => fetchStrategyCatalog(signal),
    enabled: !tradesOnly, retry: false })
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
  return <section className="workspace-page">
    <header className="page-heading">
      <h1>{tradesOnly ? 'WT 策略成交' : '策略'}</h1>
      <button onClick={refresh}>刷新</button>
    </header>
    {operations.isPending ? <p role="status">正在读取原版 WT…</p> : null}
    {operations.isError || monitor?.state === 'unavailable' ? <p role="alert">原版 WT 监控暂不可用。</p> : null}
    {monitor?.state === 'available' ? <>
      <p>{monitor.group_id} · {monitor.running === null ? '进程未监测' : monitor.running ? '策略组运行中' : '策略组已停止'}</p>
      {!tradesOnly && monitor.run_settings && <details><summary>本次启动参数</summary>
        <p>{monitor.run_settings.strategy} · {monitor.run_settings.entry}</p>
        <p>交易标的 {monitor.run_settings.instruments.join('、')} · 业绩基准 {monitor.run_settings.benchmarks.join('、') || '无'}</p>
        <dl>{Object.entries(monitor.run_settings.parameters).map(([key,value]) =>
          <div key={key}><dt>{key}</dt><dd>{String(value)}</dd></div>)}</dl>
      </details>}
      {names.length === 0 ? <p>当前策略组暂无策略记录。</p> : null}
    </> : null}
    {!tradesOnly && <GroupControl group={monitor?.state === 'available' ? monitor.group_id : undefined}
      running={monitor?.state === 'available' ? monitor.running : null} refresh={refresh} />}
    {strategy ? <>
      <label>策略 <select value={strategy} onChange={event => setSelection(event.target.value)}>
        {names.map(name => <option key={name} value={name}>{name}</option>)}
      </select></label>
      {!tradesOnly ? <p><Link to="/backtests">查看回测归档</Link></p> : null}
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
    {!tradesOnly && definitions.data?.length ? <ul aria-label="策略目录">
      {definitions.data.map(row => <li key={row.strategy_id + '@' + row.strategy_version}>
        {row.display_name}{row.strategy_version ? ' · ' + row.strategy_version : ''}
      </li>)}
    </ul> : null}
  </section>
}
