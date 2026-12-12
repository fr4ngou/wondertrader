import { useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ArchiveEntry } from './backtestApi'
import { backtestMoney } from './backtestMoney'
import { reportDate } from './backtestPresentation'
import type { Visuals } from './backtestVisualApi'
import BacktestVisualChart from './BacktestVisualChart'
import { WtpyDatasets, WtpyRunContext } from './WtpyRunDetails'
import { fetchWtpyArchive, TRADE_PAGE_SIZE, originLabels, type NativeReport } from './wtpyArchiveApi'
import type { ResearchParameters } from './workspaceAccess'

function chartData(report?: NativeReport) {
  if (!report) return undefined
  const points: [number, string][] = report.points.map(([day, nav]) => [Number(day), nav])
  let previous = Number(report.initial_capital_cny)
  let peak = previous
  const observations: Visuals['points'] = points.map(([day, value]) => {
    if (report.initial_capital_cny === null) return [day, null, null, 0, 0, 0]
    const nav = Number(value)
    peak = Math.max(peak, nav)
    const daily = previous > 0 ? (nav / previous - 1) * 100 : null
    previous = nav
    return [day, daily, (nav / peak - 1) * 100, 0, 0, 0]
  })
  return { series: { points, metrics: { initial_capital_cny: report.initial_capital_cny ?? undefined } },
    visual: { points: observations, trades_available: false } }
}

/** 原生交易行保持 CSV 顺序和十进制原文；资金图与明细共享同一份收据。 */
export default function WtpyArchiveReport({ entry, mainSelector, comparison, researchStrategy, onReplay, onOnline }: {
  /** 完成归档条目。 */ entry: ArchiveEntry
  /** 同策略、同版本用户选择的对比报告。 */ comparison?: ArchiveEntry
  /** 归档页的主报告选择器。 */ mainSelector: ReactNode
  researchStrategy?: string
  onReplay?: (input: ResearchParameters) => void
  onOnline?: (input: ResearchParameters) => void
}) {
  const [offset, setOffset] = useState(0)
  const [date, setDate] = useState<number>()
  const key = ['wtpy-backtest', entry.run_id, entry.receipt_sha256]
  const first = useQuery({ queryKey: [...key, 0], queryFn: ({ signal }) => fetchWtpyArchive(entry, 0, signal),
    retry: false, staleTime: Infinity })
  const page = useQuery({ queryKey: [...key, offset], queryFn: ({ signal }) => fetchWtpyArchive(entry, offset, signal),
    enabled: offset > 0, retry: false, staleTime: Infinity })
  const report = first.data
  const trades = (offset ? page.data : report)?.trades
  const right = useQuery({ queryKey: ['wtpy-backtest', comparison?.run_id, comparison?.receipt_sha256, 0],
    queryFn: ({ signal }) => fetchWtpyArchive(comparison!, 0, signal), enabled: !!comparison, retry: false, staleTime: Infinity })
  const chart = useMemo(() => chartData(report), [report])
  const rightChart = useMemo(() => chartData(right.data), [right.data])
  const pnl = report?.initial_capital_cny === null
  const comparable = right.data && (right.data.initial_capital_cny === null) === pnl ? rightChart : undefined
  const dayIndex = report?.funds.findIndex(row => Number(row.date) === date) ?? -1
  const selectedIndex = dayIndex >= 0 ? dayIndex : (report?.funds.length ?? 0) - 1
  const day = report?.funds[selectedIndex]
  const research = report && researchStrategy ? {
    strategy: researchStrategy, report: entry.run_id,
    start: reportDate(Math.floor(entry.configuration.start / 10000)),
    end: reportDate(Math.floor(entry.configuration.end / 10000)),
    values: report.schema === 'guanheng.wtpy-backtest-view.v2' ? report.provenance.parameters : {},
  } : undefined
  return <section className="bt-analysis" aria-label="wtpy 研究回测">
    <header className="bt-report-toolbar"><h1>wtpy 回测分析</h1>{mainSelector}</header>
    {first.isPending ? <p role="status">正在读取原生回测结果…</p> : null}
    {first.isError ? <p role="alert">原生资金与成交读取失败。<button onClick={() => void first.refetch()}>重新读取报告</button></p> : null}
    {report && chart && day ? <>
      <div className="bt-report-meta">{report.schema === 'guanheng.wtpy-backtest-view.v2' ? report.display_name : report.strategy.id} · {report.strategy.version} · 行情来源：{report.schema === 'guanheng.wtpy-backtest-view.v2' ? originLabels[report.provenance.kind] : '未记录'}</div>
      {research && (onReplay || onOnline) ? <div className="run-actions">
        {onReplay ? <button type="button" onClick={() => onReplay(research)}>按本次参数再跑</button> : null}
        {onOnline ? <button type="button" onClick={() => onOnline(research)}>带入在线预览</button> : null}
      </div> : null}
      {report.strategy.id === 'dual_thrust_etf' && <p className="bt-muted">随附的 Dual Thrust 样本使用演示价格和 10,000 倍合约乘数。下方盈亏按 WT 原始结果显示，与仿真账户资金无关。</p>}
      {comparison && right.isPending && <p role="status">正在读取对比报告…</p>}
      {comparison && right.isError && <p role="alert">对比报告读取失败。<button onClick={() => void right.refetch()}>重新读取对比报告</button></p>}
      <WtpyRunContext entry={entry} report={report} comparison={comparison && right.data ? { entry: comparison, report: right.data } : undefined} />
      <dl className="bt-metric-strip">
        <div><dt>初始本金（元）</dt><dd>{backtestMoney(report.initial_capital_cny)}</dd></div>
        <div><dt>{pnl ? '期末累计盈亏（元）' : '期末权益（元）'}</dt><dd>{backtestMoney(report.points.at(-1)![1])}</dd></div>
        <div><dt>资金记录</dt><dd>{report.funds.length} 天</dd></div>
        <div><dt>回测成交</dt><dd>{report.trades.total} 笔</dd></div>
      </dl>
      <div className="bt-analysis-grid">
        <section className="bt-chart-panel" aria-label="资金曲线"><h2>{pnl ? '累计净盈亏' : comparable ? '累计收益率对比' : '资金曲线'}</h2>
          <BacktestVisualChart left={chart.series} visual={chart.visual} right={comparable?.series} rightVisual={comparable?.visual} equityUnit={pnl ? "pnl" : "CNY"} mode={comparable && !pnl ? "return" : "nav"} markers={false} showDaySummary={false} onDay={setDate} selectedDay={Number(day.date)} />
          <p className="bt-muted bt-chart-caption">{pnl ? '累计净盈亏取自 funds.csv 的 dynbalance（已扣手续费）。' : comparable ? '两份报告分别以各自初始本金计算累计收益率。' : '日末权益 = 初始本金 + funds.csv 的 dynbalance（已扣手续费）。'}</p>
        </section>
        <section className="bt-chart-panel" aria-label="原生资金明细"><h2>当日资金</h2>
          <label className="bt-date-picker">交易日<select aria-label="选择资金日期" value={day.date} onChange={event => setDate(Number(event.target.value))}>
            {report.funds.map(row => <option key={row.date} value={row.date}>{reportDate(Number(row.date))}</option>)}</select></label>
          <dl className="bt-day-valuation">
            {[[pnl ? '日末累计盈亏（元）' : '日末权益（元）', report.points[selectedIndex][1]], ['累计净盈亏', day.dynbalance], ['平仓盈亏', day.closeprofit],
              ['持仓盈亏', day.positionprofit], ['累计手续费', day.fee]].map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}
          </dl>
        </section>
      </div>
      <section className="bt-chart-panel bt-exact-table" aria-label="逐笔成交"><h2>逐笔成交</h2>
        {offset > 0 && page.isPending ? <p role="status">正在读取成交…</p> : null}
        {page.isError ? <p role="alert">成交读取失败。<button onClick={() => void page.refetch()}>重读成交</button></p> : null}
        {trades?.items.length ? <div className="bt-trade-table" tabIndex={0} role="region" aria-label="原生逐笔成交表"><table>
          <thead><tr>{['时间', '证券代码', '买卖', '多空', '开平', '价格', '数量', '手续费（元）', '信号标签', 'K 线序号'].map(label => <th key={label}>{label}</th>)}</tr></thead>
          <tbody>{trades.items.map(row => <tr key={row.index}><td>{row.time}</td><td>{row.symbol}</td><td>{row.side === 'BUY' ? '买入' : '卖出'}</td>
            <td>{row.direction}</td><td>{row.action}</td><td>{row.price}</td><td>{row.quantity}</td><td>{row.fee_cny}</td><td>{row.tag}</td><td>{row.barno ?? "—"}</td></tr>)}</tbody>
        </table></div> : null}
        {trades?.total === 0 ? <p>本次回测没有成交。</p> : null}
        {report.trades.total > TRADE_PAGE_SIZE ? <div className="bt-pagination">
          <button disabled={offset === 0} onClick={() => setOffset(offset - TRADE_PAGE_SIZE)}>成交上一页</button>
          <span>第 {offset + 1}–{Math.min(offset + TRADE_PAGE_SIZE, report.trades.total)} 笔，共 {report.trades.total} 笔</span>
          <button disabled={offset + TRADE_PAGE_SIZE >= report.trades.total} onClick={() => setOffset(offset + TRADE_PAGE_SIZE)}>成交下一页</button>
        </div> : null}
      </section>
      {report.schema === 'guanheng.wtpy-backtest-view.v2' && <WtpyDatasets entry={entry} counts={report.datasets} hft={report.native_engine === 'HFT'} />}
    </> : null}
  </section>
}
