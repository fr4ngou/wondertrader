import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as echarts from 'echarts/core'
import { LineChart, ScatterChart, type LineSeriesOption, type ScatterSeriesOption } from 'echarts/charts'
import { DataZoomComponent, GridComponent, TooltipComponent } from 'echarts/components'
import { SVGRenderer } from 'echarts/renderers'
import { ChartZoomToolbar } from '../components/ChartZoomToolbar'
import { absoluteChinaTime } from '../components/RelativeTime'
import { consoleFetch } from '../sessionApi'
import { FinancialValue } from './FinancialValue'
import { observerChartColors, useObserverTheme } from './observerAppearance'
import { StrategySecurityLabel } from './StrategyPositionTargets'
import './live-strategy.css'
import './portfolio-surfaces.css'

echarts.use([LineChart, ScatterChart, GridComponent, TooltipComponent, DataZoomComponent, SVGRenderer])

type AllocationPosition = {
  symbol: string
  name: string | null
  quantity: number
  yesterday_quantity: number
  sellable_quantity: number
  frozen_quantity: number
  onroad_buy_quantity: number
  total_cost_cny: string | null
  cost_price_cny: string | null
  exact_cost_price_cny: string | null
  last_price_cny: string | null
  price_source: string | null
  price_observed_at: string | null
  market_value_cny: string | null
  float_profit_cny: string | null
  float_profit_pct: string | null
  opened_at: string | null
}

type AllocationOrder = {
  command: string
  decision: string
  symbol: string
  name: string | null
  day: string | null
  side: 'buy' | 'sell' | 'unknown'
  price_cny: string | null
  quantity: number
  filled: number
  remaining: number
  state: string
  broker_order_id: string | null
  accepted_at: string | null
  closed: boolean
  cancel_requested: boolean
}

type AllocationFill = {
  event_id: string
  day: string | null
  command: string
  decision: string
  symbol: string
  name: string | null
  side: 'buy' | 'sell' | 'unknown'
  quantity: number
  price_cny: string | null
  amount_cny: string | null
  fee_cny: string | null
  order_fee_cny: string | null
  shared: boolean
}

type AllocationDay = {
  date: string
  cash_cny: string | null
  market_value_cny: string | null
  equity_cny: string | null
  pnl_cny: string | null
  pnl_pct: string | null
  unrealized_cny: string | null
  realized_cny: string | null
  valuation_complete: boolean
  position_count: number
  buy_count: number
  sell_count: number
  fill_count: number
  fees_cny: string | null
  turnover_cny: string | null
}

type AllocationSummary = {
  initial_cny: string | null
  opening_value_cny: string | null
  baseline_equity_cny: string | null
  cash_cny: string | null
  frozen_cash_cny: string | null
  available_cash_cny: string | null
  total_cost_cny: string | null
  market_value_cny: string | null
  equity_cny: string | null
  pnl_cny: string | null
  pnl_pct: string | null
  unrealized_cny: string | null
  realized_cny: string | null
  fees_paid_cny: string | null
  marks_complete: boolean
  curve_replayed: boolean
}

type AllocationMember = {
  id: string
  summary: AllocationSummary
  positions: AllocationPosition[]
  orders: AllocationOrder[]
  fills: AllocationFill[]
  daily: AllocationDay[]
  security_names: Record<string, string>
}

export type StrategyAllocationPayload = {
  read_only: true
  available: boolean
  reason?: string
  live?: boolean
  trading_day?: string | null
  opening_day?: string | null
  quotes_available?: boolean
  selected_member?: string | null
  members: AllocationMember[]
  security_names?: Record<string, string>
}

const ORDER_STATES: Record<string, string> = {
  filled: '已成交',
  partial_closed: '部分成交（已结）',
  unfilled: '未成交（已结）',
  reconciling: '终态待核对',
  cancel_pending: '撤单中',
  unknown: '待核实',
  partial: '部分成交',
  pending: '已挂单',
}

const PRICE_FMT = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 4 })

function sideLabel(side: 'buy' | 'sell' | 'unknown') {
  return side === 'buy' ? '买入' : side === 'sell' ? '卖出' : '未知'
}

function pnlClass(value: string | number | null | undefined): 'financial-gain' | 'financial-loss' | undefined {
  if (value === null || value === undefined || value === '') return undefined
  const num = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(num) || num === 0) return undefined
  return num > 0 ? 'financial-gain' : 'financial-loss'
}

function pnlTone(cls?: 'financial-gain' | 'financial-loss') {
  return cls === 'financial-gain' ? 'gain' : cls === 'financial-loss' ? 'loss' : undefined
}

function formatPrice(value: string | null, title?: string | null) {
  if (value === null || value === '') return '未知'
  const num = Number(value)
  if (!Number.isFinite(num)) return value
  return <span title={title ?? value}>{PRICE_FMT.format(num)}</span>
}

function formatMoneyText(value: string | null) {
  if (value === null || value === '') return '0.00'
  const num = Number(value)
  return Number.isFinite(num)
    ? num.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : value
}

function formatPct(value: string | number | null) {
  if (value === null || value === '') return null
  const num = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(num)) return null
  return `${num > 0 ? '+' : ''}${num.toFixed(2)}%`
}

function moneyValue(value: string | null) {
  return value === null ? '未知' : <FinancialValue value={value} />
}

function AllocationCurve({
  days,
  mode,
  onModeChange,
  note,
}: {
  days: AllocationDay[]
  mode: 'pnl' | 'equity'
  onModeChange: (next: 'pnl' | 'equity') => void
  note: string
}) {
  const root = useRef<HTMLDivElement>(null)
  const theme = useObserverTheme()
  const latestDays = useRef(days)
  latestDays.current = days
  const hasCurvePoint = days.some(d => (mode === 'pnl' ? d.pnl_cny : d.equity_cny) !== null)
  const key = `${mode}:` + JSON.stringify(days.map(d => [d.date, d.pnl_cny, d.equity_cny, d.buy_count, d.sell_count]))
  useEffect(() => {
    const field = mode === 'pnl' ? 'pnl_cny' : 'equity_cny'
    if (!root.current || !days.some(d => d[field] !== null)) return
    const palette = observerChartColors(root.current)
    const chart = echarts.init(root.current, undefined, { renderer: 'svg' })
    const latestValue = [...days].reverse().find(d => d[field] !== null)?.[field]
    const latestNum = latestValue !== null && latestValue !== undefined ? Number(latestValue) : 0
    const isPnl = mode === 'pnl'
    const lineColor = isPnl ? (latestNum >= 0 ? '#c43042' : '#097954') : palette.accent
    const areaTop = isPnl
      ? latestNum >= 0
        ? 'rgba(196, 48, 66, 0.16)'
        : 'rgba(9, 121, 84, 0.16)'
      : 'rgba(11, 107, 97, 0.12)'
    const areaBottom = isPnl
      ? latestNum >= 0
        ? 'rgba(196, 48, 66, 0.01)'
        : 'rgba(9, 121, 84, 0.01)'
      : 'rgba(11, 107, 97, 0.01)'
    const series: (LineSeriesOption | ScatterSeriesOption)[] = [
      {
        name: mode === 'pnl' ? '累计净盈亏' : '总权益',
        type: 'line',
        showSymbol: true,
        symbolSize: 7,
        connectNulls: false,
        data: days.map(d => (d[field] === null ? null : Number(d[field]))),
        lineStyle: { color: lineColor, width: 2 },
        itemStyle: { color: lineColor },
        areaStyle: {
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: areaTop },
              { offset: 1, color: areaBottom },
            ],
          },
        },
      },
      {
        name: '买入',
        type: 'scatter',
        symbol: 'triangle',
        symbolSize: 11,
        itemStyle: { color: '#c43042' },
        z: 4,
        data: days.flatMap((d, i) => (d[field] !== null && d.buy_count > 0 ? [[i, Number(d[field])]] : [])),
      },
      {
        name: '卖出',
        type: 'scatter',
        symbol: 'triangle',
        symbolRotate: 180,
        symbolSize: 11,
        itemStyle: { color: '#097954' },
        z: 4,
        data: days.flatMap((d, i) => (d[field] !== null && d.sell_count > 0 ? [[i, Number(d[field])]] : [])),
      },
    ]
    chart.setOption({
      animation: false,
      grid: { left: 72, right: 24, top: 20, bottom: 32 },
      textStyle: { fontFamily: 'Segoe UI, Microsoft YaHei, sans-serif', color: palette.muted },
      xAxis: {
        type: 'category',
        data: days.map(d => d.date),
        boundaryGap: false,
        axisLabel: { color: palette.muted, hideOverlap: true },
        axisLine: { lineStyle: { color: palette.border } },
      },
      yAxis: {
        type: 'value',
        scale: true,
        splitLine: { lineStyle: { color: palette.line } },
        axisLabel: {
          color: palette.muted,
          formatter: (n: number) =>
            Math.abs(n) >= 10000 ? `${(n / 10000).toLocaleString('zh-CN', { maximumFractionDigits: 2 })}万` : `${n}`,
        },
      },
      tooltip: {
        ...palette.tooltip,
        trigger: 'axis',
        renderMode: 'richText',
        confine: true,
        axisPointer: { type: 'cross' },
        formatter: (input: unknown) => {
          const item = Array.isArray(input) ? input[0] : input
          const index = item && typeof item === 'object' && 'dataIndex' in item ? Number(item.dataIndex) : -1
          const d = latestDays.current[index]
          if (!d) return ''
          return [
            d.date,
            `总权益：${d.equity_cny ?? '未知'} 元`,
            `累计净盈亏：${d.pnl_cny ?? '未知'} 元${d.pnl_pct !== null ? ` (${Number(d.pnl_pct) > 0 ? '+' : ''}${d.pnl_pct}%)` : ''}`,
            `持仓市值：${d.market_value_cny ?? '未知'} 元`,
            `当日成交：${d.fill_count} 笔（买 ${d.buy_count} / 卖 ${d.sell_count}）`,
            `当日费用：${d.fees_cny ?? '0.00'} 元`,
          ].join('\n')
        },
      },
      dataZoom: [{ type: 'inside', zoomOnMouseWheel: 'ctrl', moveOnMouseWheel: false }],
      series,
    })
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => chart.resize())
    observer?.observe(root.current)
    return () => {
      observer?.disconnect()
      chart.dispose()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, theme])
  return (
    <div className="alloc-chart-card">
      <div className="alloc-chart-toolbar">
        <div className="alloc-chart-toolbar-left">
          <div role="group" aria-label="收益曲线口径" className="period-switch">
            <button
              type="button"
              className={mode === 'pnl' ? 'period-active' : ''}
              onClick={() => onModeChange('pnl')}
            >
              累计净盈亏
            </button>
            <button
              type="button"
              className={mode === 'equity' ? 'period-active' : ''}
              onClick={() => onModeChange('equity')}
            >
              总权益
            </button>
          </div>
          <small className="live-strategy-note">{note}</small>
        </div>
        {hasCurvePoint ? (
          <div className="alloc-chart-toolbar-right">
            <ChartZoomToolbar plot={root} />
          </div>
        ) : null}
      </div>
      {hasCurvePoint ? (
        <div
          className="live-strategy-chart"
          ref={root}
          role="img"
          aria-label={mode === 'pnl' ? '分账策略累计净盈亏曲线' : '分账策略总权益曲线'}
        />
      ) : (
        <p className="live-strategy-note" role="status">
          当前暂无完整日级估值行情，待行情返回后绘制曲线。
        </p>
      )}
    </div>
  )
}

async function fetchAllocation(groupId: string, strategyId: string, signal?: AbortSignal): Promise<StrategyAllocationPayload> {
  const qs = new URLSearchParams()
  if (groupId) qs.set('group_id', groupId)
  if (strategyId) qs.set('strategy_id', strategyId)
  const url = '/v1/ui/strategy-allocation' + (qs.toString() ? `?${qs}` : '')
  const timeout = AbortSignal.timeout(12_000)
  const response = await consoleFetch(url, {
    method: 'GET',
    cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  })
  const payload = await response.json().catch(() => undefined)
  if (!response.ok || !payload) {
    throw new Error(typeof payload?.detail === 'string' ? payload.detail : `分账账本读取失败（HTTP ${response.status}）`)
  }
  return payload as StrategyAllocationPayload
}

export default function StrategyAllocationPanel({ groupId, strategyId }: { groupId: string; strategyId: string }) {
  const [selectedMemberId, setSelectedMemberId] = useState('')
  const [curveMode, setCurveMode] = useState<'pnl' | 'equity'>('pnl')
  const [tab, setTab] = useState<'positions' | 'orders' | 'fills'>('positions')
  const [todayOnly, setTodayOnly] = useState(false)

  const query = useQuery({
    queryKey: ['strategy-allocation', groupId, strategyId],
    queryFn: ({ signal }) => fetchAllocation(groupId, strategyId, signal),
    retry: false,
    refetchOnWindowFocus: false,
  })

  if (query.isPending) {
    return (
      <section className="surface-card live-strategy-panel alloc-panel" role="status">
        正在读取分账账本…
      </section>
    )
  }
  if (query.isError) {
    return (
      <section className="surface-card live-strategy-panel alloc-panel" aria-label="策略分账账本">
        <div className="alloc-header">
          <div className="alloc-title-group">
            <h3>策略分账账本</h3>
          </div>
          <button type="button" onClick={() => void query.refetch()}>
            重试
          </button>
        </div>
        <p role="alert">{query.error instanceof Error ? query.error.message : '分账账本读取失败'}</p>
      </section>
    )
  }
  const data = query.data
  if (!data?.available || !data.members.length) {
    return (
      <section className="surface-card live-strategy-panel alloc-panel" aria-label="策略分账账本">
        <div className="alloc-header">
          <div className="alloc-title-group">
            <h3>策略分账账本</h3>
          </div>
          <button type="button" onClick={() => void query.refetch()}>
            刷新
          </button>
        </div>
        <p role="status">{data?.reason ?? '当前策略暂无分账账本记录。'}</p>
      </section>
    )
  }

  const activeId =
    (selectedMemberId && data.members.some(m => m.id === selectedMemberId) ? selectedMemberId : data.selected_member) ||
    data.members[0].id
  const member = data.members.find(m => m.id === activeId) ?? data.members[0]
  const summary = member.summary
  const names = data.security_names ?? member.security_names
  const tradingDay = data.trading_day ?? null
  const filteredOrders = todayOnly && tradingDay ? member.orders.filter(o => o.day === tradingDay) : member.orders
  const filteredFills = todayOnly && tradingDay ? member.fills.filter(f => f.day === tradingDay) : member.fills
  const latestObservedAt = member.positions.map(p => p.price_observed_at).find(Boolean) ?? null

  const totalPnlCls = pnlClass(summary.pnl_cny)
  const unrealCls = pnlClass(summary.unrealized_cny)
  const totalCostNum = summary.total_cost_cny !== null ? Number(summary.total_cost_cny) : NaN
  const unrealNum = summary.unrealized_cny !== null ? Number(summary.unrealized_cny) : NaN
  const unrealPctNum =
    Number.isFinite(totalCostNum) && totalCostNum > 0 && Number.isFinite(unrealNum)
      ? (unrealNum / totalCostNum) * 100
      : null
  const unrealPctText = formatPct(unrealPctNum)
  const eqNum = summary.equity_cny !== null ? Number(summary.equity_cny) : NaN
  const mvNum = summary.market_value_cny !== null ? Number(summary.market_value_cny) : NaN
  const posRatio =
    Number.isFinite(eqNum) && eqNum > 0 && Number.isFinite(mvNum)
      ? Math.max(0, Math.min(100, (mvNum / eqNum) * 100))
      : null
  const curveNote = !summary.curve_replayed
    ? '日级回放校验未通过，暂仅显示当前快照。'
    : member.daily.length === 1
      ? '当前仅有 1 个交易日数据，后续交易日会自动连成曲线。'
      : `共 ${member.daily.length} 个交易日（红三角买入，绿三角卖出）。`

  return (
    <section className="surface-card live-strategy-panel alloc-panel" aria-label="策略分账账本">
      <div className="alloc-header">
        <div className="alloc-title-group">
          <h3>策略分账账本</h3>
          <div className="alloc-meta-pills">
            <span className="alloc-pill alloc-pill-mode">{data.live ? 'QMT 实盘分账' : '本地仿真分账'}</span>
            {tradingDay ? <span className="alloc-pill">交易日 {tradingDay}</span> : null}
            {data.opening_day ? <span className="alloc-pill">建账日 {data.opening_day}</span> : null}
            <span className="alloc-pill">
              {latestObservedAt ? `行情 ${absoluteChinaTime(latestObservedAt)}` : data.quotes_available ? '行情已连接' : '暂未取得实时行情'}
            </span>
          </div>
        </div>
        <div className="alloc-header-actions">
          {data.members.length > 1 ? (
            <label>
              分账成员{' '}
              <select value={member.id} onChange={e => setSelectedMemberId(e.target.value)}>
                {data.members.map(m => (
                  <option key={m.id} value={m.id}>
                    {m.id}
                  </option>
                ))}
              </select>
            </label>
          ) : null}
          <button type="button" onClick={() => void query.refetch()} disabled={query.isFetching}>
            {query.isFetching ? '刷新中…' : '刷新'}
          </button>
        </div>
      </div>

      <div className="alloc-kpi-grid">
        <article className="alloc-kpi-card" data-accent="primary">
          <span className="alloc-kpi-label">总权益（元）</span>
          <div className="alloc-kpi-value-row">
            <strong>{moneyValue(summary.equity_cny)}</strong>
          </div>
          <span className="alloc-kpi-sub">期初基线 {formatMoneyText(summary.baseline_equity_cny)} 元</span>
        </article>
        <article className="alloc-kpi-card" data-pnl={pnlTone(totalPnlCls)}>
          <span className="alloc-kpi-label">累计净盈亏（元）</span>
          <div className="alloc-kpi-value-row">
            <strong className={totalPnlCls ? `${totalPnlCls} pnl-signed` : undefined}>{moneyValue(summary.pnl_cny)}</strong>
            {summary.pnl_pct !== null ? (
              <span className={`pnl-pill ${totalPnlCls ?? ''}`}>{formatPct(summary.pnl_pct)}</span>
            ) : null}
          </div>
          <span className="alloc-kpi-sub">
            已实现 {summary.realized_cny !== null ? formatMoneyText(summary.realized_cny) : '未知'} · 累计费用 {formatMoneyText(summary.fees_paid_cny)}
          </span>
        </article>
        <article className="alloc-kpi-card">
          <span className="alloc-kpi-label">持仓市值（元）</span>
          <div className="alloc-kpi-value-row">
            <strong>{moneyValue(summary.market_value_cny)}</strong>
          </div>
          {posRatio !== null ? (
            <div className="alloc-weight-track" aria-hidden="true">
              <span style={{ width: `${posRatio.toFixed(1)}%` }} />
            </div>
          ) : null}
          <span className="alloc-kpi-sub">
            {posRatio !== null ? `仓位占比 ${posRatio.toFixed(1)}% · ` : ''}持仓 {member.positions.length} 只
          </span>
        </article>
        <article className="alloc-kpi-card" data-pnl={pnlTone(unrealCls)}>
          <span className="alloc-kpi-label">浮动盈亏（元）</span>
          <div className="alloc-kpi-value-row">
            <strong className={unrealCls ? `${unrealCls} pnl-signed` : undefined}>{moneyValue(summary.unrealized_cny)}</strong>
            {unrealPctText !== null ? (
              <span className={`pnl-pill ${unrealCls ?? ''}`}>{unrealPctText}</span>
            ) : null}
          </div>
          <span className="alloc-kpi-sub">
            持仓总成本 {summary.total_cost_cny !== null ? formatMoneyText(summary.total_cost_cny) : '未知'} 元
          </span>
        </article>
      </div>

      <dl className="alloc-capital-strip">
        <div>
          <dt>可用现金（元）</dt>
          <dd>{moneyValue(summary.available_cash_cny)}</dd>
        </div>
        <div>
          <dt>冻结预留（元）</dt>
          <dd>{moneyValue(summary.frozen_cash_cny)}</dd>
        </div>
        <div>
          <dt>初始分配现金（元）</dt>
          <dd>{formatMoneyText(summary.initial_cny)}</dd>
        </div>
        <div>
          <dt>期初接管持仓（元）</dt>
          <dd>{formatMoneyText(summary.opening_value_cny)}</dd>
        </div>
      </dl>

      <AllocationCurve days={member.daily} mode={curveMode} onModeChange={setCurveMode} note={curveNote} />

      <div className="alloc-detail-section">
        <div className="alloc-detail-toolbar">
          <div role="tablist" aria-label="分账明细" className="period-switch">
            <button
              role="tab"
              type="button"
              aria-selected={tab === 'positions'}
              className={tab === 'positions' ? 'period-active' : ''}
              onClick={() => setTab('positions')}
            >
              目前持仓（{member.positions.length}）
            </button>
            <button
              role="tab"
              type="button"
              aria-selected={tab === 'orders'}
              className={tab === 'orders' ? 'period-active' : ''}
              onClick={() => setTab('orders')}
            >
              委托记录（{member.orders.length}）
            </button>
            <button
              role="tab"
              type="button"
              aria-selected={tab === 'fills'}
              className={tab === 'fills' ? 'period-active' : ''}
              onClick={() => setTab('fills')}
            >
              成交记录（{member.fills.length}）
            </button>
          </div>
          {tab !== 'positions' && tradingDay ? (
            <label>
              <input
                type="checkbox"
                checked={todayOnly}
                onChange={e => setTodayOnly(e.target.checked)}
              />{' '}
              仅当日（{tradingDay}）
            </label>
          ) : null}
        </div>

        {tab === 'positions' ? (
          member.positions.length ? (
            <div className="alloc-table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>证券</th>
                    <th className="num-col">数量（份）</th>
                    <th className="num-col">可卖（份）</th>
                    <th className="num-col">冻结 / 在途</th>
                    <th className="num-col">成本价（元）</th>
                    <th className="num-col">目前价格（元）</th>
                    <th className="num-col">持仓市值（元）</th>
                    <th className="num-col">浮盈浮亏（元）</th>
                    <th className="num-col">盈亏率</th>
                  </tr>
                </thead>
                <tbody>
                  {member.positions.map(pos => {
                    const fpClass = pnlClass(pos.float_profit_cny)
                    const pctClass = pnlClass(pos.float_profit_pct)
                    return (
                      <tr key={pos.symbol}>
                        <td>
                          <div className="alloc-security-cell">
                            <StrategySecurityLabel symbol={pos.symbol} names={names} />
                          </div>
                        </td>
                        <td className="num-col">{pos.quantity.toLocaleString('zh-CN')}</td>
                        <td className="num-col">{pos.sellable_quantity.toLocaleString('zh-CN')}</td>
                        <td className="num-col">
                          {pos.frozen_quantity.toLocaleString('zh-CN')} / {pos.onroad_buy_quantity.toLocaleString('zh-CN')}
                        </td>
                        <td className="num-col">{formatPrice(pos.cost_price_cny, pos.exact_cost_price_cny)}</td>
                        <td className="num-col">
                          {formatPrice(
                            pos.last_price_cny,
                            pos.price_source === 'daily_close'
                              ? '日线收盘价'
                              : pos.price_source === 'cached_snapshot'
                                ? '上次快照价'
                                : '最新快照价',
                          )}
                        </td>
                        <td className="num-col">{moneyValue(pos.market_value_cny)}</td>
                        <td className={['num-col', fpClass ? `${fpClass} pnl-signed` : ''].filter(Boolean).join(' ')}>
                          {moneyValue(pos.float_profit_cny)}
                        </td>
                        <td className="num-col">
                          {pos.float_profit_pct !== null ? (
                            <span className={`pnl-pill ${pctClass ?? ''}`}>{formatPct(pos.float_profit_pct)}</span>
                          ) : (
                            '未知'
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
                <tfoot>
                  <tr>
                    <td colSpan={6}>合计（{member.positions.length} 只）</td>
                    <td className="num-col">{moneyValue(summary.market_value_cny)}</td>
                    <td className={['num-col', unrealCls ? `${unrealCls} pnl-signed` : ''].filter(Boolean).join(' ')}>
                      {moneyValue(summary.unrealized_cny)}
                    </td>
                    <td className="num-col">
                      {unrealPctText !== null ? (
                        <span className={`pnl-pill ${unrealCls ?? ''}`}>{unrealPctText}</span>
                      ) : (
                        '—'
                      )}
                    </td>
                  </tr>
                </tfoot>
              </table>
            </div>
          ) : (
            <p role="status">当前暂无持仓。</p>
          )
        ) : null}

        {tab === 'orders' ? (
          filteredOrders.length ? (
            <div className="alloc-table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>日期</th>
                    <th>证券</th>
                    <th>方向</th>
                    <th className="num-col">委托价（元）</th>
                    <th className="num-col">委托量</th>
                    <th className="num-col">已成交</th>
                    <th className="num-col">未成交</th>
                    <th>状态</th>
                    <th>委托编号</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredOrders.map(order => (
                    <tr key={order.command}>
                      <td>{order.day ?? '未知'}</td>
                      <td>
                        <div className="alloc-security-cell">
                          <StrategySecurityLabel symbol={order.symbol} names={names} />
                        </div>
                      </td>
                      <td>
                        <span className="trade-side-badge" data-side={order.side}>
                          {sideLabel(order.side)}
                        </span>
                      </td>
                      <td className="num-col">{formatPrice(order.price_cny)}</td>
                      <td className="num-col">{order.quantity.toLocaleString('zh-CN')}</td>
                      <td className="num-col">{order.filled.toLocaleString('zh-CN')}</td>
                      <td className="num-col">{order.remaining.toLocaleString('zh-CN')}</td>
                      <td>
                        <span className="trade-state-badge" data-state={order.state}>
                          {ORDER_STATES[order.state] ?? order.state}
                        </span>
                      </td>
                      <td>{order.broker_order_id ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p role="status">{todayOnly ? '当日暂无委托记录。' : '暂无委托记录。'}</p>
          )
        ) : null}

        {tab === 'fills' ? (
          filteredFills.length ? (
            <div className="alloc-table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>日期</th>
                    <th>证券</th>
                    <th>方向</th>
                    <th className="num-col">成交价（元）</th>
                    <th className="num-col">成交量</th>
                    <th className="num-col">成交额（元）</th>
                    <th className="num-col">手续费（元）</th>
                    <th>归属</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredFills.map(fill => (
                    <tr key={`${fill.event_id}:${fill.command}`}>
                      <td>{fill.day ?? '未知'}</td>
                      <td>
                        <div className="alloc-security-cell">
                          <StrategySecurityLabel symbol={fill.symbol} names={names} />
                        </div>
                      </td>
                      <td>
                        <span className="trade-side-badge" data-side={fill.side}>
                          {sideLabel(fill.side)}
                        </span>
                      </td>
                      <td className="num-col">{formatPrice(fill.price_cny)}</td>
                      <td className="num-col">{fill.quantity.toLocaleString('zh-CN')}</td>
                      <td className="num-col">{moneyValue(fill.amount_cny)}</td>
                      <td className="num-col">{moneyValue(fill.fee_cny)}</td>
                      <td>{fill.shared ? '合单分摊' : '独立'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p role="status">{todayOnly ? '当日暂无成交记录。' : '暂无成交记录。'}</p>
          )
        ) : null}
      </div>
    </section>
  )
}
