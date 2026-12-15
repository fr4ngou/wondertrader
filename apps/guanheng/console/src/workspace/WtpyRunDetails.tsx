import { reportPct } from './backtestPresentation'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ArchiveEntry } from './backtestApi'
import { reportDate } from './backtestPresentation'
import { isObject } from './backtestV2'
import { tableFields, datasetLabels, fetchWtpyRows, originLabels, type Dataset, type NativeReport, TRADE_PAGE_SIZE } from './wtpyArchiveApi'

const unknownValue = '未记录'
const minute = (value: number) => `${reportDate(Math.floor(value / 10000))} ${String(value).slice(-4, -2)}:${String(value).slice(-2)}`
const historyDay = (value: number | null) => value === null ? unknownValue : reportDate(value)
const sourceLabel = (value: string) => ({ qmt_proxy: 'QMT Proxy', wt_local: 'WT 本地 DSB', wtpy_callback: 'wtpy 回调' })[value] ?? value

/** 单份或两份归档分别展示运行口径；文件摘要和参数均取自对应收据。 */
export function WtpyRunContext({ entry, report, comparison }: {
  /** 当前归档的起止分钟和身份。 */ entry: ArchiveEntry
  /** 主报告的已校验数据。 */ report: NativeReport
  /** 同策略、同版本的独立对比归档。 */ comparison?: { entry: ArchiveEntry; report: NativeReport }
}) {
  const columns = [{ entry, report }, ...(comparison ? [comparison] : [])]
  const rows = columns.map(({ entry: item, report: value }) => {
    const meta = value.schema === 'guanheng.wtpy-backtest-view.v2' ? value : null
    const p = meta?.provenance
    return {
      '运行 ID': value.run_id,
      '行情来源': p ? originLabels[p.kind] : unknownValue,
      '交易标的': p?.instruments?.join('、') ?? unknownValue,
      '业绩基准': p?.benchmarks ? p.benchmarks.join('、') || '无' : unknownValue,
      '模拟滑点': p?.slippage ? p.slippage.unit === 'bps' ? '万分之 ' + p.slippage.value : p.slippage.value + ' 跳' : unknownValue,
      '累计收益率': reportPct(item.summary?.performance?.total_return_pct ?? null),
      '最大日末回撤': reportPct(item.summary?.performance?.observed_max_drawdown_pct ?? null),
      '累计净盈亏（元）': value.funds.at(-1)?.dynbalance ?? unknownValue,
      '累计手续费（元）': value.funds.at(-1)?.fee ?? unknownValue,
      '成交笔数': String(value.trades.total),
      '读取通道': sourceLabel(value.source),
      '初始本金（元）': value.initial_capital_cny ?? unknownValue,
      '回测日期范围': minute(item.configuration.start) + ' 至 ' + minute(item.configuration.end),
      '历史窗口（含预热）': p ? historyDay(p.history_start) + ' 至 ' + historyDay(p.history_end) : unknownValue,
      '行情复权': p?.adjustment === 'none' ? '不复权' : p?.adjustment || unknownValue,
      '行情快照 SHA-256': p?.snapshot_sha256 ?? unknownValue,
      '费率 SHA-256': p?.fees_sha256 ?? unknownValue,
      'Porter SHA-256': meta?.configuration.porter_sha256 ?? unknownValue,
      '策略参数': p ? JSON.stringify(p.parameters, null, 2) : unknownValue,
    }
  })
  return <details className="bt-chart-panel wtpy-context" open={comparison ? true : undefined}>
    <summary>{comparison ? '主报告与对比报告的运行条件' : '行情来源与运行参数'}</summary>
    <div className="bt-trade-table" tabIndex={0}><table>
      <thead><tr><th>项目</th><th>主报告</th>{comparison && <th>对比报告</th>}</tr></thead>
      <tbody>{(Object.keys(rows[0]) as (keyof typeof rows[0])[]).map(label =>
        <tr key={label}><th scope="row">{label}</th>{rows.map((row, i) => <td key={columns[i].report.run_id}>{row[label]}</td>)}</tr>)}</tbody>
    </table></div>
  </details>
}

/** 显示附带的公开决策。具备观衡目标或退出信息时直接展开业务字段，其余记录保持 JSON 结构。 */
function Decision({ row }: { /** 策略生成的一条决策记录。 */ row: Record<string, unknown> }) {
  const values = isObject(row.result) ? row.result : row
  const targets = isObject(values.targets) ? values.targets : null
  return <div className="wtpy-decision">
    {typeof row.trading_date === 'number' && <strong>{reportDate(row.trading_date)}</strong>}
    {typeof row.status === 'string' && <p>状态 · {row.status}</p>}
    {typeof row.reason === 'string' && row.reason && <p>原因 · {row.reason}</p>}
    {targets && <section aria-label="目标权重"><h3>目标权重</h3><dl className="bt-day-valuation">{Object.entries(targets).map(([code, weight]) =>
      <div key={code}><dt>{code}</dt><dd>{typeof weight === 'number' ? weight.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 8 }) : JSON.stringify(weight)}</dd></div>)}</dl></section>}
    {isObject(values.exit_paths) && Object.keys(values.exit_paths).length > 0 && <p>退出路径 · {JSON.stringify(values.exit_paths)}</p>}
    <details open={!targets && !('status' in row)}><summary>完整决策记录</summary><pre>{JSON.stringify(row, null, 2)}</pre></details>
  </div>
}

/** 各表单独分页，只读取用户当前选择的文件，原始交易行不排序、不重新计量。 */
export function WtpyDatasets({ entry, counts, hft = false }: {
  /** 已核验的报告身份。 */ entry: ArchiveEntry
  hft?: boolean
  /** 每种附件的总行数；null 表示未归档。 */ counts: Record<Dataset, number | null>
}) {
  const [table, setTable] = useState<Dataset>('positions')
  const [offset, setOffset] = useState(0)
  const total = counts[table]
  const limit = table === 'decisions' ? 1 : TRADE_PAGE_SIZE
  const page = useQuery({
    queryKey: ['wtpy-table', entry.run_id, entry.receipt_sha256, table, offset, limit],
    queryFn: ({ signal }) => fetchWtpyRows(entry, table, total!, offset, limit, signal, hft),
    enabled: total !== null && total > 0, retry: false, staleTime: Infinity,
  })
  const label = datasetLabels[table]
  const fields = table === 'decisions' ? null : Object.entries(tableFields(table, hft))
  return <section className="bt-chart-panel bt-exact-table" aria-label="回测明细">
    <h2>回测明细</h2>
    <div className="bt-segments wtpy-tables" role="group" aria-label="选择明细表">
      {(Object.keys(datasetLabels) as Dataset[]).map(kind => <button key={kind} aria-pressed={table === kind}
        onClick={() => { setTable(kind); setOffset(0) }}>{datasetLabels[kind]}{counts[kind] !== null && `（${counts[kind]}）`}</button>)}
    </div>
    {total === null ? <p>本报告未提供{label}。</p> : total === 0 ? <p>已归档，{label}共 0 条。</p> : <>
      {page.isPending && <p role="status">正在读取{label}…</p>}
      {page.isError && <p role="alert">{label}读取失败。<button onClick={() => void page.refetch()}>重读{label}</button></p>}
      {page.data && (fields ? <div className="bt-trade-table" role="region" aria-label={label} tabIndex={0}><table>
        <thead><tr>{fields.map(([field, heading]) => <th key={field}>{heading}</th>)}</tr></thead>
        <tbody>{page.data.map((row, i) => <tr key={offset + i}>{fields.map(([field]) => <td key={field}>{String(row[field])}</td>)}</tr>)}</tbody>
      </table></div> : page.data.map((row, i) => <Decision key={offset + i} row={row} />))}
      {total > limit && <div className="bt-pagination">
        <button disabled={offset === 0} onClick={() => setOffset(offset - limit)}>{label}上一页</button>
        {table === 'decisions' ? <label>选择记录 <input aria-label="决策记录序号" type="number" min={1} max={total}
          key={offset} defaultValue={offset + 1} onBlur={e => {
            const index = e.currentTarget.valueAsNumber
            if (Number.isSafeInteger(index) && index >= 1 && index <= total) setOffset(index - 1)
            else e.currentTarget.value = String(offset + 1)
          }} onKeyDown={e => { if (e.key === 'Enter') e.currentTarget.blur() }} /> / {total}</label>
        : <span>第 {offset + 1}–{Math.min(offset + limit, total)} 条，共 {total} 条</span>}
        <button disabled={offset + limit >= total} onClick={() => setOffset(offset + limit)}>{label}下一页</button>
      </div>}
    </>}
  </section>
}
