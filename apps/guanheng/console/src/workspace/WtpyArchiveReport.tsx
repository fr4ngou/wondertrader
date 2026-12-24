import { Link, useInRouterContext } from 'react-router-dom'
import { reportDraft } from './StrategyLaunch'
import { request, type ControlAccess } from './WtRunControls'
import { ReplayCandles } from './ReplayCandles'
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ArchiveEntry } from './backtestApi'
import { backtestMoney } from './backtestMoney'
import { reportDate, reportPct } from './backtestPresentation'
import type { Visuals } from './backtestVisualApi'
import BacktestVisualChart from './BacktestVisualChart'
import { WtpyDatasets, WtpyRunContext } from './WtpyRunDetails'
import { fetchWtpyArchive, TRADE_PAGE_SIZE, originLabels, type NativeReport } from './wtpyArchiveApi'
import type { ResearchParameters } from './workspaceAccess'

export function PortfolioSummary({ portfolio }: { /** 已核验的组合报告。 */ portfolio: NonNullable<NativeReport['portfolio']> }) {
  return <section className="surface-card run-summary"><h2>组合概览 · 本地 DSB</h2>
        <p>本金 {portfolio.initial / 1000} 元 · 权益 {portfolio.equity / 1000} 元 · 净盈亏 {portfolio.pnl / 1000} 元</p>
        <details><summary>模拟委托 · {portfolio.orders.length} 笔</summary>
          <div className="portfolio-scroll"><table><thead><tr><th>时点</th><th>标的</th><th>方向</th><th>净需求</th><th>成交</th></tr></thead>
            <tbody>{portfolio.orders.map((order, index) => <tr key={index}><td>{String(order.time)}</td>
              <td>{String(order.code)}</td><td>{order.side === 1 ? '买' : '卖'}</td>
              <td>{String(order.requested)}</td><td>{String(order.filled)}</td></tr>)}</tbody></table></div></details>
        <p>最大回撤 {(portfolio.max_drawdown * 100).toFixed(2)}% · 未成交 {portfolio.unexecuted_qty} · 冲突 {portfolio.conflict_qty}</p>
        <p>成交对账：组 {portfolio.reconciliation.group_total_filled_qty} / 成员 {portfolio.reconciliation.member_allocated_filled_qty} · 权益差额 {portfolio.reconciliation.residual} 厘</p>
        <h3>成员贡献</h3>
        <div className="portfolio-scroll portfolio-overview"><table><thead><tr><th>成员</th><th>净盈亏（元）</th><th>手续费（元）</th><th>未成交</th><th>冲突</th><th>收益率</th></tr></thead>
          <tbody>{Object.entries(portfolio.members).map(([name, value]) => <tr key={name}><td>{name}</td>
            <td>{value.pnl / 1000}</td><td>{value.fees / 1000}</td><td>{value.unexecuted_qty}</td>
            <td>{value.conflict_qty}</td><td>{value.return_pct == null ? '—' : value.return_pct.toFixed(2) + '%'}</td></tr>)}</tbody></table></div>
        {Object.entries(portfolio.members).map(([name, value]) => <details key={name}>
          <summary>{name} · 净盈亏 {value.pnl / 1000} 元 · 手续费 {value.fees / 1000} 元 · 未成交 {value.unexecuted_qty} · 冲突 {value.conflict_qty}{value.return_pct != null && ' · 收益率 ' + value.return_pct.toFixed(2) + '%'}</summary>
          <div className="portfolio-scroll"><table><thead><tr><th>时点</th><th>标的</th><th>事件</th><th>数量</th><th>说明</th></tr></thead>
            <tbody>{[...(value.signals ?? []).map(row => ({ ...row, event: '目标' })),
              ...(value.trades ?? []).map(row => ({ ...row, event: row.side === 1 ? '买入' : '卖出' })),
              ...(value.exceptions ?? []).map(row => ({ ...row, event: '未成交' }))]
              .sort((left, right) => left.time - right.time).map((row, index) =>
                <tr key={index}><td>{row.time}</td><td>{row.code}</td><td>{row.event}</td>
                  <td>{row.quantity ?? row.target}</td><td>{row.reason ?? (row.price == null ? '—' : row.price / 1000 + ' 元')}</td></tr>)}</tbody></table></div>
        </details>)}
        <details><summary>冻结参数与模拟条件</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify(portfolio.snapshot, null, 2)}</pre></details>
      </section>
}

function chartData(report?: NativeReport) {
  if (!report) return undefined
  const points: [number, string][] = report.points.map(([day, nav]) => [Number(day), nav])
  let previous = Number(report.initial_capital_cny)
  let peak = previous
  const counts = report.schema === 'guanheng.wtpy-backtest-view.v2' ? report.trade_days : undefined
  const observations: Visuals['points'] = points.map(([day, value]) => {
    const nav = Number(value)
    const { buy = 0, sell = 0 } = counts?.[day] ?? {}
    peak = Math.max(peak, nav)
    if (report.initial_capital_cny === null) return [day, null, nav - peak, buy, sell, 0]
    const daily = previous > 0 ? (nav / previous - 1) * 100 : null
    previous = nav
    return [day, daily, (nav / peak - 1) * 100, buy, sell, 0]
  })
  return { series: { points, metrics: { initial_capital_cny: report.initial_capital_cny ?? undefined } },
    visual: { points: observations, trades_available: !!counts } }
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
  const [selectedTrade, setSelectedTrade] = useState<number>()
  const [locate, setLocate] = useState(false)
  const target = useRef<HTMLTableRowElement>(null)
  const [markers, setMarkers] = useState(true)
  const [date, setDate] = useState<number>()
  const key = ['wtpy-backtest', entry.run_id, entry.receipt_sha256]
  const first = useQuery({ queryKey: [...key, 0], queryFn: ({ signal }) => fetchWtpyArchive(entry, 0, signal),
    retry: false, staleTime: Infinity })
  const page = useQuery({ queryKey: [...key, offset], queryFn: ({ signal }) => fetchWtpyArchive(entry, offset, signal),
    enabled: offset > 0, retry: false, staleTime: Infinity })
  const report = first.data
  const trades = (offset ? page.data : report)?.trades
  useEffect(() => {
    if (locate && target.current) {
      target.current.scrollIntoView?.({ block: 'center' })
      setLocate(false)
    }
  }, [locate, trades, selectedTrade])
  function selectDay(value: number) {
    setDate(value)
    setSelectedTrade(undefined)
    setLocate(false)
  }
  const right = useQuery({ queryKey: ['wtpy-backtest', comparison?.run_id, comparison?.receipt_sha256, 0],
    queryFn: ({ signal }) => fetchWtpyArchive(comparison!, 0, signal), enabled: !!comparison, retry: false, staleTime: Infinity })
  const chart = useMemo(() => chartData(report), [report])
  const rightChart = useMemo(() => chartData(right.data), [right.data])
  const pnl = report?.initial_capital_cny === null
  const comparable = right.data && (right.data.initial_capital_cny === null) === pnl ? rightChart : undefined
  const dayIndex = report?.funds.findIndex(row => Number(row.date) === date) ?? -1
  const selectedIndex = dayIndex >= 0 ? dayIndex : (report?.funds.length ?? 0) - 1
  const day = report?.funds[selectedIndex]
  const meta = report?.schema === 'guanheng.wtpy-backtest-view.v2' ? report.provenance : undefined
  const routed = useInRouterContext()
  const portfolio = report?.portfolio
  const source = report && reportDraft(report)
  const groupId = source?.group_id
  const control = useQuery({ queryKey: groupId ? ['strategy-control', groupId] : ['strategy-control'],
    enabled: routed && !!onOnline && !!source,
    queryFn: ({ signal }) => request<ControlAccess>('strategy-control' + (groupId ? '?group_id=' + encodeURIComponent(groupId) : ''), 'GET', undefined, signal) })
  const available = control.data?.strategies?.some(choice => choice.id === source?.strategy &&
    choice.strategy_version === source?.version && !choice.unavailable)
  const destination = source && new URLSearchParams({ strategy: source.strategy + '@' + source.version,
    source_report: entry.run_id, ...(source.group_id ? { monitor_group: source.group_id } : {}) })
  const research = report && researchStrategy ? {
    strategy: researchStrategy, report: entry.run_id,
    start: reportDate(Math.floor(entry.configuration.start / 10000)),
    end: reportDate(Math.floor(entry.configuration.end / 10000)),
    values: meta?.parameters ?? {}, instruments: meta?.instruments, benchmarks: meta?.benchmarks, slippage: meta?.slippage,
  } : undefined
  return <section className="bt-analysis" aria-label="wtpy 研究回测">
    <header className="bt-report-toolbar"><h1>wtpy 回测分析</h1>{mainSelector}</header>
    {first.isPending ? <p role="status">正在读取原生回测结果…</p> : null}
    {first.isError ? <p role="alert">原生资金与成交读取失败。<button onClick={() => void first.refetch()}>重新读取报告</button></p> : null}
    {report && chart && day ? <>
      {routed && source && <div className="run-actions">
        <Link to={'/strategy-management?' + destination} state={{ draft: source }}>返回策略配置</Link>
        {onOnline && (available && (!groupId || control.data?.enabled)
          ? <Link to={'/strategies?' + destination + '&launch=1'} state={{ draft: source }}>用本次参数启动在线</Link>
          : <span>{control.isPending ? '正在核对在线版本' : '缺少对应在线版本或部署权限'}</span>)}
      </div>}
      {portfolio && <PortfolioSummary portfolio={portfolio} />}
      <div className="bt-report-meta">{report.schema === 'guanheng.wtpy-backtest-view.v2' ? report.display_name : report.strategy.id} · {report.strategy.version} · 行情来源：{report.schema === 'guanheng.wtpy-backtest-view.v2' ? originLabels[report.provenance.kind] : '未记录'}</div>
      {!portfolio && research && (onReplay || (!routed && onOnline)) ? <div className="run-actions">
        {onReplay ? <button type="button" onClick={() => onReplay(research)}>按本次参数再跑</button> : null}
        {!routed && onOnline ? <button type="button" onClick={() => onOnline(research)}>带入在线预览</button> : null}
      </div> : null}
      {report.strategy.id === 'dual_thrust_etf' && meta?.kind === 'local_csv' && <p className="bt-muted">随附的 Dual Thrust 样本使用演示价格和 10,000 倍合约乘数。下方盈亏按 WT 原始结果显示，与仿真账户资金无关。</p>}
      {comparison && right.isPending && <p role="status">正在读取对比报告…</p>}
      {comparison && right.isError && <p role="alert">对比报告读取失败。<button onClick={() => void right.refetch()}>重新读取对比报告</button></p>}
      {comparison && right.data && !comparable && <p role="alert">一份报告未记录本金，无法将净盈亏和收益率放在同一张图里。下方只绘制主报告。</p>}
      {comparison && right.data && (report.funds.length !== right.data.funds.length ||
        report.funds.some((f, i) => f.date !== right.data?.funds[i]?.date)) &&
        <p role="status">两份报告的交易日不完全相同。曲线按各自起点计算，不能直接比较区间收益。</p>}
      <WtpyRunContext entry={entry} report={report} comparison={comparison && right.data ? { entry: comparison, report: right.data } : undefined} />
      <dl className="bt-metric-strip wtpy-totals">
        <div><dt>初始本金（元）</dt><dd>{backtestMoney(report.initial_capital_cny)}</dd></div>
        <div><dt>{pnl ? '期末累计盈亏（元）' : '期末权益（元）'}</dt><dd>{backtestMoney(report.points.at(-1)![1])}</dd></div>
        {!pnl && <div><dt>累计净盈亏（元）</dt><dd>{backtestMoney(report.funds.at(-1)!.dynbalance)}</dd></div>}
        <div><dt>累计手续费（元）</dt><dd>{backtestMoney(report.funds.at(-1)!.fee)}</dd></div>
        {!pnl && entry.summary?.performance && <>
          <div><dt>累计收益率</dt><dd>{reportPct(entry.summary.performance.total_return_pct)}</dd></div>
          <div><dt>最大日末回撤</dt><dd>{reportPct(entry.summary.performance.observed_max_drawdown_pct)}</dd></div>
        </>}
        <div><dt>资金记录</dt><dd>{report.funds.length} 天</dd></div>
        <div><dt>回测成交</dt><dd>{report.trades.total} 笔</dd></div>
      </dl>
      <div className="bt-analysis-grid">
        <section className="bt-chart-panel" aria-label="资金曲线"><h2>{pnl ? '累计净盈亏' : comparable ? '累计收益率对比' : '资金曲线'}</h2>
          {chart.visual.trades_available && <label className="bt-marker-toggle">
            <input type="checkbox" checked={markers} onChange={e => setMarkers(e.target.checked)} /> 成交标记（按成交日期）
          </label>}
          <BacktestVisualChart left={chart.series} visual={chart.visual} right={comparable?.series} rightVisual={comparable?.visual} equityUnit={pnl ? "pnl" : "CNY"} mode={comparable && !pnl ? "return" : "nav"} markers={markers} showDaySummary={false} onDay={selectDay} selectedDay={Number(day.date)} />
          <p className="bt-muted bt-chart-caption">{pnl ? '累计净盈亏已扣手续费。未记录本金，下图按金额显示日末盈亏相对历史峰值的回撤，起点为 0 元。' : comparable ? '两份报告分别以各自初始本金计算累计收益率。' : '日末权益 = 初始本金 + funds.csv 的 dynbalance（已扣手续费）。'}</p>
        </section>
        <section className="bt-chart-panel" aria-label="原生资金明细"><h2>当日资金</h2>
          <label className="bt-date-picker">交易日<select aria-label="选择资金日期" value={day.date} onChange={event => selectDay(Number(event.target.value))}>
            {report.funds.map(row => <option key={row.date} value={row.date}>{reportDate(Number(row.date))}</option>)}</select></label>
          <dl className="bt-day-valuation">
            {[[pnl ? '日末累计盈亏（元）' : '日末权益（元）', report.points[selectedIndex][1]], ['累计净盈亏', day.dynbalance], ['平仓盈亏', day.closeprofit],
              ['持仓盈亏', day.positionprofit], ['累计手续费', day.fee]].map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}
          </dl>
        </section>
      </div>
      {report.schema === 'guanheng.wtpy-backtest-view.v2' && report.replay ?
        <ReplayCandles key={report.run_id} replay={report.replay} day={day.date} markers={markers} onSelect={(tradingDay, firstTrade, scroll = false) => {
          setLocate(scroll)
          setDate(tradingDay)
          setSelectedTrade(firstTrade)
          if (firstTrade !== undefined) setOffset(Math.floor(firstTrade / TRADE_PAGE_SIZE) * TRADE_PAGE_SIZE)
        }} /> : <p className="bt-muted">本报告未保存回放 K 线。</p>}
      {report.schema === 'guanheng.wtpy-backtest-view.v2' && report.outcomes && report.datasets.closes ? (
        <section className="bt-chart-panel bt-exact-table" aria-label="平仓分析">
          <h2>平仓分析</h2>
          <div className="bt-trade-table" tabIndex={0}><table>
            <thead><tr>{['方向', '平仓记录', '盈利', '亏损', '持平', '胜率', '平仓毛盈亏（元）'].map(label =>
              <th key={label}>{label}</th>)}</tr></thead>
            <tbody>{report.outcomes.map(row => {
              const total = row.wins + row.losses + row.flat
              return <tr key={row.side}><th scope="row">{{ ALL: '全部', LONG: '多头', SHORT: '空头' }[row.side]}</th>
                <td>{total}</td><td>{row.wins}</td><td>{row.losses}</td><td>{row.flat}</td>
                <td>{total ? (row.wins * 100 / total).toFixed(2) + '%' : '—'}</td>
                <td>{backtestMoney(row.gross)}</td></tr>
            })}</tbody>
          </table></div>
          <p className="bt-muted">胜率为盈利记录数除以全部平仓记录数。未平仓浮盈和手续费不计入本表。</p>
        </section>
      ) : null}
      <section className="bt-chart-panel bt-exact-table" aria-label="逐笔成交"><h2>逐笔成交</h2>
        {offset > 0 && page.isPending ? <p role="status">正在读取成交…</p> : null}
        {page.isError ? <p role="alert">成交读取失败。<button onClick={() => void page.refetch()}>重读成交</button></p> : null}
        {trades?.items.length ? <div className="bt-trade-table" tabIndex={0} role="region" aria-label="原生逐笔成交表"><table>
          <thead><tr>{['时间', '证券代码', '买卖', '多空', '开平', '价格', '数量', '手续费（元）', '信号标签', 'K 线序号'].map(label => <th key={label}>{label}</th>)}</tr></thead>
          <tbody>{trades.items.map(row => <tr key={row.index} ref={row.index === selectedTrade ? target : null} aria-selected={row.index === selectedTrade}
            style={row.index === selectedTrade ? { backgroundColor: 'var(--accent-soft)' } : undefined}><td>{row.time}</td><td>{row.symbol}</td><td>{row.side === 'BUY' ? '买入' : '卖出'}</td>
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
