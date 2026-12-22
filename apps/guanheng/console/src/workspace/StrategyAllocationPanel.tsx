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

function pnlClass(value: string | null) {
  if (value === null) return undefined
  const num = Number(value)
  if (!Number.isFinite(num) || num === 0) return undefined
  return num > 0 ? 'financial-gain' : 'financial-loss'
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

function moneyValue(value: string | null) {
  return value === null ? '未知' : <FinancialValue value={value} />
}

function AllocationCurve({ days, mode }: { days: AllocationDay[]; mode: 'pnl' | 'equity' }) {
  const root = useRef<HTMLDivElement>(null)
  const theme = useObserverTheme()
  const latestDays = useRef(days)
  latestDays.current = days
  const key = `${mode}:` + JSON.stringify(days.map(d => [d.date, d.pnl_cny, d.equity_cny, d.buy_count, d.sell_count]))
  useEffect(() => {
    const field = mode === 'pnl' ? 'pnl_cny' : 'equity_cny'
    if (!root.current || !days.some(d => d[field] !== null)) return
    const palette = observerChartColors(root.current)
    const chart = echarts.init(root.current, undefined, { renderer: 'svg' })
    const series: (LineSeriesOption | ScatterSeriesOption)[] = [
      {
        name: mode === 'pnl' ? '累计净盈亏' : '总权益',
        type: 'line',
        showSymbol: true,
        symbolSize: 7,
        connectNulls: false,
        data: days.map(d => (d[field] === null ? null : Number(d[field]))),
        lineStyle: { color: palette.accent, width: 2 },
        itemStyle: { color: palette.accent },
      },
      {
        name: '买入',
        type: 'scatter',
        symbol: 'triangle',
        symbolSize: 11,
        itemStyle: { color: '#d74654' },
        z: 4,
        data: days.flatMap((d, i) => (d[field] !== null && d.buy_count > 0 ? [[i, Number(d[field])]] : [])),
      },
      {
        name: '卖出',
        type: 'scatter',
        symbol: 'triangle',
        symbolRotate: 180,
        symbolSize: 11,
        itemStyle: { color: '#008763' },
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
            `累计净盈亏：${d.pnl_cny ?? '未知'} 元${d.pnl_pct !== null ? ` (${d.pnl_pct}%)` : ''}`,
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
    <>
      <ChartZoomToolbar plot={root} />
      <div
        className="live-strategy-chart"
        ref={root}
        role="img"
        aria-label={mode === 'pnl' ? '分账策略累计净盈亏曲线' : '分账策略总权益曲线'}
      />
    </>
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
      <section className="surface-card live-strategy-panel" role="status">
        正在读取分账账本…
      </section>
    )
  }
  if (query.isError) {
    return (
      <section className="surface-card live-strategy-panel" aria-label="策略分账账本">
        <div className="live-strategy-heading">
          <h3>策略分账账本</h3>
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
      <section className="surface-card live-strategy-panel" aria-label="策略分账账本">
        <div className="live-strategy-heading">
          <h3>策略分账账本</h3>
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
  const hasCurvePoint = member.daily.some(d => (curveMode === 'pnl' ? d.pnl_cny : d.equity_cny) !== null)
  const latestObservedAt = member.positions.map(p => p.price_observed_at).find(Boolean) ?? null

  return (
    <section className="surface-card live-strategy-panel" aria-label="策略分账账本">
      <div className="live-strategy-heading">
        <div>
          <h3>策略分账账本</h3>
          <span>
            {data.live ? 'QMT 实盘分账' : '本地仿真分账'}
            {tradingDay ? ` · 交易日 ${tradingDay}` : ''}
            {data.opening_day ? ` · 建账日 ${data.opening_day}` : ''}
            {latestObservedAt ? ` · 行情 ${absoluteChinaTime(latestObservedAt)}` : data.quotes_available ? '' : ' · 暂未取得实时行情'}
          </span>
        </div>
        <div className="strategy-page-controls">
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

      <div className="live-strategy-metrics" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))' }}>
        <div>
          <small>总权益（元）</small>
          <strong>{moneyValue(summary.equity_cny)}</strong>
        </div>
        <div>
          <small>累计净盈亏（元）</small>
          <strong className={pnlClass(summary.pnl_cny)}>
            {moneyValue(summary.pnl_cny)}
            {summary.pnl_pct !== null ? <small style={{ marginBottom: 0 }}> ({Number(summary.pnl_pct) > 0 ? '+' : ''}{summary.pnl_pct}%)</small> : null}
          </strong>
        </div>
        <div>
          <small>持仓市值（元）</small>
          <strong>{moneyValue(summary.market_value_cny)}</strong>
        </div>
        <div>
          <small>浮动盈亏（元）</small>
          <strong className={pnlClass(summary.unrealized_cny)}>{moneyValue(summary.unrealized_cny)}</strong>
        </div>
        <div>
          <small>可用现金（元）</small>
          <strong>{moneyValue(summary.available_cash_cny)}</strong>
        </div>
        <div>
          <small>冻结预留（元）</small>
          <strong>{moneyValue(summary.frozen_cash_cny)}</strong>
        </div>
        <div>
          <small>期初基线（元）</small>
          <strong>{moneyValue(summary.baseline_equity_cny)}</strong>
          <small style={{ marginBottom: 0 }}>
            初始现金 {formatMoneyText(summary.initial_cny)} · 接管持仓 {formatMoneyText(summary.opening_value_cny)} · 累计费用 {formatMoneyText(summary.fees_paid_cny)}
          </small>
        </div>
      </div>

      <div style={{ marginTop: 18 }}>
        <div className="live-day-picker">
          <div role="group" aria-label="收益曲线口径" className="period-switch">
            <button
              type="button"
              className={curveMode === 'pnl' ? 'period-active' : ''}
              onClick={() => setCurveMode('pnl')}
            >
              累计净盈亏
            </button>
            <button
              type="button"
              className={curveMode === 'equity' ? 'period-active' : ''}
              onClick={() => setCurveMode('equity')}
            >
              总权益
            </button>
          </div>
          {!summary.curve_replayed ? (
            <small className="live-strategy-note">日级回放校验未通过，暂仅显示当前快照。</small>
          ) : member.daily.length === 1 ? (
            <small className="live-strategy-note">当前仅有 1 个交易日数据，后续交易日会自动连成曲线。</small>
          ) : (
            <small className="live-strategy-note">共 {member.daily.length} 个交易日（红三角买入，绿三角卖出）。</small>
          )}
        </div>
        {hasCurvePoint ? (
          <AllocationCurve days={member.daily} mode={curveMode} />
        ) : (
          <p className="live-strategy-note" role="status">
            当前暂无完整日级估值行情，待行情返回后绘制曲线。
          </p>
        )}
      </div>

      <div style={{ marginTop: 18 }}>
        <div className="live-day-picker">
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
            <div className="live-table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>证券</th>
                    <th>数量（份）</th>
                    <th>可卖（份）</th>
                    <th>冻结 / 在途</th>
                    <th>成本价（元）</th>
                    <th>目前价格（元）</th>
                    <th>持仓市值（元）</th>
                    <th>浮盈浮亏（元）</th>
                    <th>盈亏率</th>
                  </tr>
                </thead>
                <tbody>
                  {member.positions.map(pos => (
                    <tr key={pos.symbol}>
                      <td>
                        <StrategySecurityLabel symbol={pos.symbol} names={names} />
                      </td>
                      <td>{pos.quantity.toLocaleString('zh-CN')}</td>
                      <td>{pos.sellable_quantity.toLocaleString('zh-CN')}</td>
                      <td>
                        {pos.frozen_quantity.toLocaleString('zh-CN')} / {pos.onroad_buy_quantity.toLocaleString('zh-CN')}
                      </td>
                      <td>{formatPrice(pos.cost_price_cny, pos.exact_cost_price_cny)}</td>
                      <td>
                        {formatPrice(
                          pos.last_price_cny,
                          pos.price_source === 'daily_close'
                            ? '日线收盘价'
                            : pos.price_source === 'cached_snapshot'
                              ? '上次快照价'
                              : '最新快照价',
                        )}
                      </td>
                      <td>{moneyValue(pos.market_value_cny)}</td>
                      <td className={pnlClass(pos.float_profit_cny)}>{moneyValue(pos.float_profit_cny)}</td>
                      <td className={pnlClass(pos.float_profit_pct)}>
                        {pos.float_profit_pct !== null ? `${Number(pos.float_profit_pct) > 0 ? '+' : ''}${pos.float_profit_pct}%` : '未知'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p role="status">当前暂无持仓。</p>
          )
        ) : null}

        {tab === 'orders' ? (
          filteredOrders.length ? (
            <div className="live-table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>日期</th>
                    <th>证券</th>
                    <th>方向</th>
                    <th>委托价（元）</th>
                    <th>委托量</th>
                    <th>已成交</th>
                    <th>未成交</th>
                    <th>状态</th>
                    <th>委托编号</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredOrders.map(order => (
                    <tr key={order.command}>
                      <td>{order.day ?? '未知'}</td>
                      <td>
                        <StrategySecurityLabel symbol={order.symbol} names={names} />
                      </td>
                      <td>{sideLabel(order.side)}</td>
                      <td>{formatPrice(order.price_cny)}</td>
                      <td>{order.quantity.toLocaleString('zh-CN')}</td>
                      <td>{order.filled.toLocaleString('zh-CN')}</td>
                      <td>{order.remaining.toLocaleString('zh-CN')}</td>
                      <td>{ORDER_STATES[order.state] ?? order.state}</td>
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
            <div className="live-table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>日期</th>
                    <th>证券</th>
                    <th>方向</th>
                    <th>成交价（元）</th>
                    <th>成交量</th>
                    <th>成交额（元）</th>
                    <th>手续费（元）</th>
                    <th>归属</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredFills.map(fill => (
                    <tr key={`${fill.event_id}:${fill.command}`}>
                      <td>{fill.day ?? '未知'}</td>
                      <td>
                        <StrategySecurityLabel symbol={fill.symbol} names={names} />
                      </td>
                      <td>{sideLabel(fill.side)}</td>
                      <td>{formatPrice(fill.price_cny)}</td>
                      <td>{fill.quantity.toLocaleString('zh-CN')}</td>
                      <td>{moneyValue(fill.amount_cny)}</td>
                      <td>{moneyValue(fill.fee_cny)}</td>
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
