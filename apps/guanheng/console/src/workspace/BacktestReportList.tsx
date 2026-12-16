import { useState } from 'react'
import { WTPY_ARCHIVE_SCOPE, type ArchiveEntry, type ArchiveSummary } from './backtestApi'
import BacktestReturnPreview from './BacktestReturnPreview'
import { backtestMoney } from './backtestMoney'
import { reportDate, reportPct, reportStarted } from './backtestPresentation'

export type ReportItem = {
  /** 同一运行、完成收据和报告摘要的归档条目。 */ entry: ArchiveEntry
  /** 完成证明绑定的归属、本金和绩效预览。 */ summary: ArchiveSummary
}

/** 当前策略内选择主报告及可选对比报告。 */
export default function BacktestReportList({ reports, pending, unclassified = 0, onOpen }: {
  /** 按运行时间倒序排列的同策略报告。 */ reports: ReportItem[]
  /** 仍有报告在核验身份；此时空列表保持加载状态。 */ pending: boolean
  /** 已完成但本次归属不可读的条目数；避免将未知归属误称策略无报告。 */ unclassified?: number
  /** 打开所选主报告和同策略可选对比报告。 */ onOpen: (run: string, compare?: string) => void
}) {
  const [mainId, setMainId] = useState('')
  const [compareId, setCompareId] = useState('')
  const main = reports.find(item => item.entry.run_id === mainId) ?? reports[0]
  const canCompare = (item: ReportItem) => item !== main && (main.entry.scope === WTPY_ARCHIVE_SCOPE) === (item.entry.scope === WTPY_ARCHIVE_SCOPE)
  const compare = reports.find(item => item.entry.run_id === compareId && canCompare(item))
  const label = (item: ReportItem) => `${item.entry.started_at_local ? reportStarted(item.entry) + " · " : ""}${item.summary.initial_capital_cny === null ? '本金未记录' : backtestMoney(item.summary.initial_capital_cny) + '元'} · 至${reportDate(Math.floor(item.entry.configuration.end / 10000))}`
  const hasReturns = reports.some(item => item.summary.initial_capital_cny !== null)
  const hasTotals = reports.some(item => item.summary.net_pnl_cny !== undefined)
  return <>
    <p className="bt-list-count">当前策略的回测 · {unclassified ? `已识别 ${reports.length} 份` : `${reports.length} 份已完成报告`}</p>
    {pending ? <p role="status">正在读取报告列表…</p> : null}
    {!reports.length && !pending ? <p role="status">{unclassified ? '部分报告归属尚未取得，可重读报告目录。' : '该策略暂无已保存的回测报告。'}</p> : null}
    {reports.length ? <>
      {reports.some(r => r.summary.initial_capital_cny === null) && <p className="bt-muted">未记录本金的报告仅展示金额，不计算收益率和回撤百分比。</p>}
      <div className="bt-report-list" role="region" aria-label="策略回测列表" tabIndex={0}><table>
        <thead><tr><th>主报告</th><th>运行时间</th><th>回测区间</th><th>初始本金（元）</th>{hasTotals && <><th>净盈亏（元）</th><th>累计手续费（元）</th><th>成交笔数</th></>}{hasReturns && <><th>总收益</th><th>最大日末回撤</th></>}<th>操作</th></tr></thead>
        <tbody>{reports.map((item, index) => {
          const preview = item.summary.performance
          return <tr key={item.entry.run_id} className={item === main ? 'bt-list-main' : ''}>
            <td><input type="radio" name="backtest-main" aria-label={`主报告 ${index + 1}`} checked={item === main} onChange={() => {
              setMainId(item.entry.run_id)
              if (compare && (compare === item || (compare.entry.scope === WTPY_ARCHIVE_SCOPE) !== (item.entry.scope === WTPY_ARCHIVE_SCOPE))) setCompareId('')
            }} /></td>
            <td data-label="运行时间" title="回测机器的本地启动时间">{reportStarted(item.entry)}</td>
            <td data-label="回测区间"><strong>{reportDate(item.summary.evaluation_start ?? Math.floor(item.entry.configuration.start / 10000))} 至 {reportDate(Math.floor(item.entry.configuration.end / 10000))}</strong><small>{item.entry.configuration.label} · {item.entry.record_count} 期</small></td>
            <td data-label="初始本金（元）">{backtestMoney(item.summary.initial_capital_cny)}</td>
            {hasTotals && <>
              <td data-label="净盈亏（元）">{backtestMoney(item.summary.net_pnl_cny ?? null)}</td>
              <td data-label="累计手续费（元）">{backtestMoney(item.summary.fees_cny ?? null)}</td>
              <td data-label="成交笔数">{item.summary.trade_count ?? '—'}</td>
            </>}
            {hasReturns && <><td className="bt-return" data-label="总收益"><div className="bt-list-return">
              <span>{reportPct(preview?.total_return_pct ?? null)}</span>
              {preview?.points.length ? <BacktestReturnPreview points={preview.points} count={item.entry.record_count} /> : null}
            </div></td>
            <td data-label="最大日末回撤">{reportPct(preview?.observed_max_drawdown_pct ?? null)}</td></>}
            <td><div className="bt-list-actions"><button onClick={() => onOpen(item.entry.run_id)}>查看分析</button>
              <button aria-pressed={item === compare} disabled={!canCompare(item)} onClick={() => setCompareId(item === compare ? '' : item.entry.run_id)}>{item === compare ? '取消对比' : '设为对比'}</button></div></td>
          </tr>
        })}</tbody>
      </table></div>
      <div className="bt-list-selection"><span><b>主报告：</b>{label(main)}{compare ? <><br className="bt-mobile-break" /><b>对比报告：</b>{label(compare)}</> : null}</span>
        <button onClick={() => onOpen(main.entry.run_id, compare?.entry.run_id)}>{compare ? '打开对比分析' : '打开回测分析'}</button></div>
    </> : null}
  </>
}
