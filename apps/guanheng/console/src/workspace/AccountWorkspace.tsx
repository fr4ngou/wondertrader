import { WorkspaceDock } from './WorkspaceDock'
import { OverviewDashboard, type OrderAttention } from './OverviewDashboard'
import { useMemo, useState } from 'react'
import { NavLink } from 'react-router-dom'
import { FinancialValue } from './FinancialValue'
import { useQuery } from '@tanstack/react-query'
import { absoluteChinaTime } from '../components/RelativeTime'
import type { Capabilities } from './IndependentApp'
import type { AccountField, AccountGroup, AccountKind, AccountRow } from './accountApi'
import { useAccountReadView } from './useAccountReadView'
import { LastUpdate } from './LastUpdate'
import { useReadRefresh } from './useReadRefresh'
import { StatusBadge } from './StatusBadge'
import { useWorkspaceAccess } from './workspaceAccess'
import { attributionMatcher, fetchAttribution } from './accountAttribution'
import './portfolio-surfaces.css'

const names: Record<AccountKind, string> = { position: '持仓', order: '委托', deal: '成交', account: '资金' }
const columns: Record<Exclude<AccountKind, 'account'>, [string, string][]> = {
  position: [['direction', '持仓方向'], ['quantity', '总量'], ['sellable', '可卖'], ['cost_price', '成本价'], ['market_value', '市值'],
    ['position_profit', '持仓盈亏'], ['float_profit', '浮动盈亏'], ['yesterday', '来源昨持数量'], ['frozen', '来源冻结数量'], ['onroad', '在途数量']],
  order: [['side', '方向'], ['quantity', '委托量'], ['filled', '已成交'], ['remaining', '未成交量'], ['price', '委托价'], ['state', '来源状态码'], ['cancel', '撤拒数量'], ['date', '来源日期'], ['time', '来源时间']],
  deal: [['side', '方向'], ['quantity', '成交量'], ['price', '成交价'], ['amount', '成交额'], ['date', '来源日期'], ['time', '来源时间']],
}
const NUM_COLS = new Set([
  'quantity', 'sellable', 'cost_price', 'market_value', 'position_profit', 'float_profit',
  'yesterday', 'frozen', 'onroad', 'filled', 'remaining', 'price', 'cancel', 'amount',
  'working_quantity', 'average_fill_price',
])
const PNL_COLS = new Set(['position_profit', 'float_profit'])
const money = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 4 })
const orderStates: Record<string, string> = {
  pending: '待报', accepted: '已报', partially_filled: '部分成交', filled: '已成交',
  cancel_pending: '撤单待确认', canceled: '已撤', rejected: '已拒绝', unknown: '待核实',
}

function resolveField(row: AccountRow, kind: AccountKind, key: string): AccountField | undefined {
  if (kind === 'position' && key === 'cost_price') {
    const avg = row.fields.average_price
    if (avg?.availability === 'present') return avg
    return row.fields.open_price
  }
  return row.fields[key]
}

function pnlClass(value: number | string | null | undefined): 'financial-gain' | 'financial-loss' | undefined {
  if (value === null || value === undefined || value === '') return undefined
  const numeric = typeof value === 'number' ? value : Number(String(value).trim())
  if (!Number.isFinite(numeric) || numeric === 0) return undefined
  return numeric > 0 ? 'financial-gain' : 'financial-loss'
}

function fieldText(field?: AccountField, side = false, currency = false, price = false, direction = false) {
  if (!field || field.availability !== 'present') return field?.availability === 'invalid' ? '来源值无效' : '未知'
  if (side && (field.value === 48 || field.value === 49)) {
    const isBuy = field.value === 48
    return <span className="trade-side-badge" data-side={isBuy ? 'buy' : 'sell'}>{isBuy ? '买入' : '卖出'}</span>
  }
  if (direction && typeof field.value === 'string' && field.value) {
    return <span className="trade-side-badge" data-side="long">{field.value}</span>
  }
  if (currency && (typeof field.value === 'number' || typeof field.value === 'string')) return <FinancialValue value={field.value} />
  if (price && (typeof field.value === 'number' || typeof field.value === 'string')) {
    if (typeof field.value === 'number') return Number.isFinite(field.value) ? money.format(field.value) : '未知'
    const text = field.value.trim()
    const numeric = Number(text)
    return text !== '' && Number.isFinite(numeric) ? <span title={field.value}>{money.format(numeric)}</span> : field.value
  }
  return typeof field.value === 'number' ? money.format(field.value) : field.value ?? '未知'
}

function timeText(value: string | null) {
  return value && Number.isFinite(Date.parse(value)) ? absoluteChinaTime(value) : '未知'
}

/** 原生观察发布接收时点，主动查询发布完成时点。 */
function groupTime(group?: AccountGroup) {
  return group?.observed_at ?? group?.received_at ?? group?.execution_finished_at ?? null
}

function latestObservation(groups: (AccountGroup | undefined)[]) {
  let latest: string | null = null
  for (const group of groups) {
    const at = group?.status === 'complete' ? groupTime(group) : null
    if (at && (!latest || Date.parse(at) > Date.parse(latest))) latest = at
  }
  return latest
}

function numericField(field?: AccountField): number | null {
  if (field?.availability !== 'present' || field.value === null || String(field.value).trim() === '') return null
  const number = Number(field.value)
  return Number.isFinite(number) ? number : null
}

function fieldPnlClass(field?: AccountField) {
  return pnlClass(numericField(field))
}

/** 汇总同一完整持仓批次；任一持仓金额未知时保留整体未知。 */
function positionTotal(group: AccountGroup | undefined, field: 'market_value' | 'float_profit') {
  if (group?.status !== 'complete') return null
  let total = 0
  for (const row of group.rows) {
    if (numericField(row.fields.quantity) === 0) continue
    const value = numericField(row.fields[field])
    if (value === null) return null
    total += value
  }
  return Number.isFinite(total) ? total : null
}

function orderAttention(group?: AccountGroup): OrderAttention {
  const result = { working: 0, partial: 0, rejected: 0, unverified: true }
  if (!group || group.status !== 'complete' || group.freshness === 'stale') return result
  result.unverified = false
  for (const row of group.rows) {
    const remaining = numericField(row.fields.working_quantity)
    const status = row.fields.normalized_status?.value
    if (remaining === null) result.unverified = true
    else if (remaining > 0) {
      result.working += 1
      if (status === 'partially_filled') result.partial += 1
    }
    if (status === 'rejected') result.rejected += 1
  }
  return result
}

function RowIdentity({ row, kind, names }: { row: AccountRow; kind: AccountKind; names?: Record<string, string> }) {
  const id = row.identity
  const symbol = id.m_strInstrumentID ? `${id.m_strInstrumentID}.${id.m_strExchangeID ?? '?'}` : id.wt_symbol ?? '证券未知'
  const securityName = Object.hasOwn(names ?? {}, symbol) ? names?.[symbol] : undefined
  return <><td>{securityName ? <div className="alloc-security-cell"><span>{securityName}</span><small>{symbol}</small></div> : symbol}</td>{kind !== 'position' ? <td>{kind === 'deal' ? id.m_strTradeID ?? '未知' : id.m_strOrderSysID ?? '未知'}
    {kind === 'deal' ? <small>委托：{id.m_strOrderSysID ?? '未知'}</small> : null}</td> : null}</>
}

export default function AccountWorkspace({ capability, view = 'account', initialOrderFilter = '', initialRunFilter = '', initialSymbolFilter = '',
  initialRecordKind = 'order', observationAvailable = false }: {
  capability: Capabilities['features'][string]; view?: 'account' | 'trading-records' | 'overview'
  initialOrderFilter?: string; initialRunFilter?: string; initialSymbolFilter?: string; initialRecordKind?: 'order' | 'deal'; observationAvailable?: boolean
}) {
  const recordsOnly = view === 'trading-records'
  const labels = {
    account: { title: '账户', description: '查看券商资金、持仓、委托与成交；每类数据保留自己的来源时间。', badge: '只读账户' },
    'trading-records': { title: '交易记录', description: '查看券商全账户委托与成交；与账户页共用读取结果，各类记录保留自己的来源时间。', badge: '只读记录' },
    overview: { title: '总览', description: '账户资金与记录概况。', badge: '只读总览' },
  }[view]
  const tabs: ('position' | 'order' | 'deal')[] = recordsOnly ? ['order', 'deal'] : ['position', 'order', 'deal']
  const [tab, setTab] = useState<'position' | 'order' | 'deal'>(recordsOnly ? initialRecordKind : 'position')
  const [page, setPage] = useState(0)
  const [orderFilter, setOrderFilter] = useState(initialOrderFilter)
  const [runFilter, setRunFilter] = useState(initialRunFilter)
  const [symbolFilter, setSymbolFilter] = useState(initialSymbolFilter)
  const { directAccount, account, accountGeneration, permissions } = useWorkspaceAccess()
  const attribution = useQuery({ queryKey: ['account-attribution', account?.scope_id, account?.trading_day, accountGeneration],
    queryFn: ({ signal }) => fetchAttribution(signal), retry: false, refetchInterval: 10_000,
    gcTime: 0, enabled: directAccount && permissions?.account.enabled === true && recordsOnly && Boolean(account?.scope_id && account?.trading_day) })
  const evidence = !attribution.isError && account && attribution.data?.scope_id === account.scope_id
    && attribution.data.trading_day === account.trading_day && attribution.data.status !== 'unavailable' ? attribution.data : undefined
  const runFor = useMemo(() => attributionMatcher(evidence?.records ?? []), [evidence])
  const runs = useMemo(() => [...new Set(evidence?.records.map(row => row.run_id) ?? [])], [evidence])
  const query = useAccountReadView(capability)
  const { busy, refresh } = useReadRefresh(query)
  const data = query.data?.current
  const publication = data?.schema_version === '4.0' ? data.publication : null
  const funds = query.data?.complete.account ?? data?.groups.account
  const fundRow = funds?.status === 'complete' ? funds.rows[0] : undefined
  const group = query.data?.complete[tab] ?? data?.groups[tab]
  const fundsPrevious = data?.groups.account.status === 'unavailable' && funds?.status === 'complete'
  const groupPrevious = data?.groups[tab].status === 'unavailable' && group?.status === 'complete'
  const records = group?.rows.filter(row => {
    if (!recordsOnly || tab === 'position') return true
    if (symbolFilter && ![row.identity.m_strInstrumentID, row.identity.wt_symbol,
      `${row.identity.m_strInstrumentID}.${row.identity.m_strExchangeID}`,
      data?.security_names?.[`${row.identity.m_strInstrumentID}.${row.identity.m_strExchangeID}`]]
      .some(value => value?.toUpperCase().includes(symbolFilter.toUpperCase()))) return false
    if (directAccount && runFilter && runFor(row, tab) !== runFilter) return false
    if (tab === 'order' && orderFilter === 'working') return (numericField(row.fields.working_quantity) ?? 0) > 0
    return tab !== 'order' || !orderFilter || row.fields.normalized_status?.value === orderFilter
  }) ?? []
  const pages = Math.max(1, Math.ceil(records.length / 50))
  const pageIndex = Math.min(page, pages - 1)
  const readEnabled = directAccount ? permissions?.account.enabled : capability.available
  const state = !readEnabled ? 'unconfigured'
    : publication && !['ready', 'refreshing'].includes(publication.state) ? publication.state
      : data?.status ?? 'waiting'
  const warning = ({ stopped: '已停止', degraded: '更新失败', unconfigured: '未配置',
    partial: '部分可用', unavailable: '不可用' } as Record<string, string>)[state]
  const accountSource = data?.groups.account.source
  const proxyLabel = accountSource?.kind === 'qmt_proxy_observation'
    ? `QMT Proxy · ${accountSource.environment === 'simulation' ? '仿真盘' : '实盘'}` : null
  const fundsAt = groupTime(funds)
  const latest = publication?.last_success_at ?? latestObservation(
    view === 'overview' ? [funds, ...tabs.map(kind => query.data?.complete[kind] ?? data?.groups[kind])]
      : recordsOnly ? [group] : [funds, group])
  const positionGroup = directAccount ? query.data?.complete.position : query.data?.complete.position ?? data?.groups.position
  const holdingValue = numericField(fundRow?.fields.market_value) ?? positionTotal(positionGroup, 'market_value')
  const accountProfit = numericField(fundRow?.fields.float_profit)
  // 账户页兜底汇总仅在持仓批次非空时计算，避免空持仓 + 资金不可用时显示 0。
  const accountPositionGroup = query.data?.complete.position ?? data?.groups.position
  // 总览使用仍在有效期内的已核验持仓批次。
  const overviewAccountProfit = !directAccount || funds?.trading_day === account?.trading_day ? accountProfit : null
  const overviewPositionGroup = !directAccount || accountPositionGroup?.trading_day === account?.trading_day
    ? accountPositionGroup : undefined
  const floatingProfit = overviewAccountProfit ?? positionTotal(overviewPositionGroup, 'float_profit')
  const hasPositiveHoldings = Boolean(accountPositionGroup?.status === 'complete'
    && accountPositionGroup.rows.some(row => (numericField(row.fields.quantity) ?? 0) > 0))
  const accountHoldingValue = numericField(fundRow?.fields.market_value)
    ?? (hasPositiveHoldings ? positionTotal(accountPositionGroup, 'market_value') : null)
  const accountFloatingProfit = accountProfit
    ?? (hasPositiveHoldings ? positionTotal(accountPositionGroup, 'float_profit') : null)
  const floatingProfitPnl = pnlClass(floatingProfit)
  const accountFloatingPnl = pnlClass(accountFloatingProfit)
  const pnlTone = (cls?: 'financial-gain' | 'financial-loss') =>
    cls === 'financial-gain' ? 'gain' : cls === 'financial-loss' ? 'loss' : undefined
  const accountStatus = (overview: boolean) => <div className="account-heading-meta">
    <div className="account-heading-status" role="status" aria-label="账户状态">
      {warning ? <StatusBadge state={state} label={`账户 · ${warning}`} /> : null}
      {proxyLabel ? <small>{proxyLabel}</small> : null}
      {publication?.state === 'degraded' ? <small>最近发布 {timeText(publication.updated_at)} · 上次成功 {timeText(publication.last_success_at)}</small>
        : latest ? <LastUpdate at={latest} />
          : <small>{permissions?.account.reason ?? capability.reason ?? (data ? '暂无可用时间' : '等待账户数据')}</small>}
    </div>
    <button onClick={refresh} disabled={busy || permissions?.account.enabled === false}>
      {overview ? (busy ? '更新中…' : '刷新') : (busy ? '正在读取账户…' : '刷新账户')}
    </button>
  </div>
  if (view === 'overview') return <section className="workspace-page account-workspace overview-workspace">
    <header className="page-heading account-page-heading"><h1>总览</h1>{accountStatus(true)}</header>
    {query.isError ? <p role="alert">{query.error.message}</p> : null}
    <OverviewDashboard orders={orderAttention(query.isError ? undefined : data?.groups.order)}
      observationAvailable={observationAvailable} account={<><section className="overview-financials" aria-label="账户金额">
      {!directAccount && funds && (fundsPrevious || funds.freshness === 'stale')
        ? <small role="status">资金延迟 · 原观测时间 {timeText(fundsAt)}</small>
        : funds?.status === 'unavailable' ? <small role="status">资金不可用 · {funds.reason}</small> : null}
      <div className="overview-amounts">
        <article className="surface-card"><h2>总持仓金额（元）</h2><strong>{holdingValue === null ? '未知' : <FinancialValue value={holdingValue} />}</strong>
          {holdingValue !== null ? <small>{numericField(fundRow?.fields.market_value) !== null ? '账户证券市值' : '按持仓汇总'}</small> : null}</article>
        <article className="surface-card"><h2>总金额（元）</h2><strong>{fieldText(fundRow?.fields.total_asset, false, true)}</strong>
          {fundRow ? <small>账户总资产</small> : null}</article>
        <article className="surface-card"><h2>浮动盈亏（元）</h2><strong className={floatingProfitPnl ? `${floatingProfitPnl} pnl-signed` : undefined}>
          {floatingProfit === null ? '未知' : <FinancialValue value={floatingProfit} />}</strong>
          {floatingProfit !== null ? <small>{overviewAccountProfit === null ? '按持仓汇总' : '账户发布'}</small> : null}</article>
      </div>
      <dl className="overview-secondary-funds">
        <div><dt>账户可用资金（元）</dt><dd>{fieldText(fundRow?.fields.available, false, true)}</dd></div>
        <div><dt>账户冻结现金（元）</dt><dd>{fieldText(fundRow?.fields.frozen_cash, false, true)}</dd></div>
      </dl>
    </section>
    <div className="overview-counts">{(['position', 'order', 'deal'] as const).map(kind => {
      const records = query.data?.complete[kind] ?? data?.groups[kind]
      return <article className="surface-card" key={kind}><h2>{names[kind]}记录</h2>
        <strong>{records?.status === 'complete' ? records.rows.length.toLocaleString('zh-CN') : directAccount ? '待核实' : '—'}</strong>
        {records?.status === 'unavailable' ? <small role="status">{records.reason ?? '数据不可用'}</small>
          : !directAccount && (records?.freshness === 'stale' || data?.groups[kind].status === 'unavailable')
            ? <small role="status">数据延迟 · 原观测时间 {timeText(groupTime(records))}</small> : null}
      </article>
    })}</div>
    <nav className="overview-links" aria-label="账户快捷入口"><NavLink to="/account">资金与持仓 →</NavLink>
      <NavLink to="/orders">委托与成交 →</NavLink></nav></>} />
  </section>
  const fundsContent = data ? <>
    <div className="account-funds">
      <article className="surface-card" data-accent="primary">
        <h2>总资产（元）</h2>
        <strong title={fundRow?.fields.total_asset?.reason ?? undefined}>{fieldText(fundRow?.fields.total_asset, false, true)}</strong>
      </article>
      <article className="surface-card">
        <h2>持仓市值（元）</h2>
        <strong>{accountHoldingValue === null ? '未知' : <FinancialValue value={accountHoldingValue} />}</strong>
      </article>
      <article className="surface-card" data-pnl={pnlTone(accountFloatingPnl)}>
        <h2>浮动盈亏（元）</h2>
        <strong className={accountFloatingPnl ? `${accountFloatingPnl} pnl-signed` : undefined}>
          {accountFloatingProfit === null ? '未知' : <FinancialValue value={accountFloatingProfit} />}
        </strong>
      </article>
      <article className="surface-card">
        <h2>可用资金（元）</h2>
        <strong title={fundRow?.fields.available?.reason ?? undefined}>{fieldText(fundRow?.fields.available, false, true)}</strong>
      </article>
      <article className="surface-card">
        <h2>冻结现金（元）</h2>
        <strong title={fundRow?.fields.frozen_cash?.reason ?? undefined}>{fieldText(fundRow?.fields.frozen_cash, false, true)}</strong>
      </article>
      <article className="surface-card">
        <h2>来源手续费（元）</h2>
        <strong title={fundRow?.fields.commission?.reason ?? undefined}>{fieldText(fundRow?.fields.commission, false, true)}</strong>
      </article>
    </div>
      {funds ? <>{fundsPrevious || funds.status !== 'complete' || funds.rows.length === 0 ? <p>{fundsPrevious ? `本轮资金未更新，保留上次成功结果。原观测时间 ${timeText(fundsAt)}。${data.groups.account.reason ?? ''}` : funds.status !== 'complete' ? funds.reason ?? '本轮资金查询未完成，金额保持未知。' : funds.rows.length === 0 ? '本轮资金返回为空，未作为零资产处理。' : ''}</p> : null}
        {fundRow ? <details className="account-more-funds"><summary>更多资金字段</summary><dl className="account-money-details">{[['previous_balance', '前余额'], ['frozen_margin', '冻结保证金'], ['frozen_commission', '冻结手续费'], ['position_profit', '持仓盈亏'], ['float_profit', '浮动盈亏']].map(([key, label]) => {
          const isPnl = key === 'position_profit' || key === 'float_profit'
          const cls = isPnl ? fieldPnlClass(fundRow.fields[key]) : undefined
          return <div key={key}><dt>{label}（元）</dt><dd className={cls ? `${cls} pnl-signed` : undefined} title={fundRow.fields[key]?.reason ?? undefined}>{fieldText(fundRow.fields[key], false, true)}</dd></div>
        })}</dl></details> : null}</> : null}
  </> : null
  const recordsContent = data ? <>
    <div role="tablist" aria-label={recordsOnly ? '交易记录类型' : '账户记录'} className="period-switch">{tabs.map((kind, index, kinds) => <button role="tab" className={tab === kind ? 'period-active' : ''} tabIndex={tab === kind ? 0 : -1} aria-selected={tab === kind} id={`account-tab-${kind}`} aria-controls={`account-panel-${kind}`} key={kind}
        onClick={() => { setTab(kind); setPage(0) }} onKeyDown={event => {
          const target = event.key === 'ArrowRight' ? kinds[(index + 1) % kinds.length] : event.key === 'ArrowLeft' ? kinds[(index + kinds.length - 1) % kinds.length]
            : event.key === 'Home' ? kinds[0] : event.key === 'End' ? kinds[kinds.length - 1] : null
          if (target) { event.preventDefault(); setTab(target); setPage(0); document.getElementById(`account-tab-${target}`)?.focus() }
        }}>{names[kind]}</button>)}</div>
      {group ? <article className="surface-card" role="tabpanel" id={`account-panel-${tab}`} aria-labelledby={`account-tab-${tab}`}>
        <div className="account-table-heading"><h2>{names[tab]}</h2>
          {tab === 'position' && group.status === 'complete' && hasPositiveHoldings ? <div className="account-table-summary">
            <span>共 {records.length} 只持仓</span>
            {accountFloatingProfit !== null ? <span className={`pnl-pill ${accountFloatingPnl ?? ''} ${accountFloatingPnl ? 'pnl-signed' : ''}`}>
              浮盈亏 <FinancialValue value={accountFloatingProfit} />
            </span> : null}
          </div> : null}
          {groupPrevious
            ? <small role="status">数据延迟 · 原观测时间 {timeText(groupTime(group))}</small> : null}
        </div>
        {groupPrevious ? <p role="status">本轮{names[tab]}未更新，保留上次成功结果。{data.groups[tab].reason}</p> : null}
        {recordsOnly && directAccount ? <div className="run-actions account-filters">
          <label>证券<input value={symbolFilter} onChange={event => { setSymbolFilter(event.target.value); setPage(0) }} /></label>
          {tab === 'order' ? <label>委托状态<select value={orderFilter} onChange={event => { setOrderFilter(event.target.value); setPage(0) }}>
            <option value="">全部</option><option value="working">在挂</option><option value="partially_filled">部分成交</option>
            <option value="cancel_pending">撤单待确认</option><option value="rejected">拒单</option>
          </select></label> : null}
          <label>本次运行<select value={runFilter} disabled={!runs.length && !runFilter}
            onChange={event => { setRunFilter(event.target.value); setPage(0) }}>
            <option value="">全部记录</option>
            {runFilter && !runs.includes(runFilter) ? <option value={runFilter}>{runFilter}（暂无匹配）</option> : null}
            {runs.map(run => <option key={run} value={run}>{run}</option>)}</select></label>
          {runFilter && !runs.includes(runFilter) ? <small>{attribution.isPending ? '正在核对账户归属…' : '暂无可核实的本次运行记录，可切换至全部记录。'}</small>
            : !evidence || !runs.length ? <small>{attribution.isPending ? '正在核对账户归属…' : attribution.data?.reason ?? '暂无归属证据，显示账户原始记录。'}</small>
              : evidence.status === 'partial' ? <small>{evidence.reason ?? '当前归属证据覆盖部分记录。'}</small> : null}
        </div> : null}
        {group.status === 'unavailable' ? <p role="status">{group.reason ?? `本轮${names[tab]}查询未完成，请稍后重读。`}</p>
          : group.rows.length === 0 ? <p role="status">{group.freshness === 'stale' ? `上次核验的${names[tab]}为 0 条。`
            : group.source?.kind === 'wt_native_observation' ? `最近发布的${names[tab]}观察为空。` : `本轮${names[tab]}查询完整，返回 0 条记录。`}</p>
            : !records.length ? <p role="status">{tab === 'order' && orderFilter === 'working' && group.rows.some(row => numericField(row.fields.working_quantity) === null)
              ? '未确认在挂委托，部分记录的在挂数量待核实。' : '当前筛选下暂无记录。'}</p>
            : <div className="account-table-scroll" tabIndex={0} role="region" aria-label={`${names[tab]}明细，可横向滚动`}><table><thead><tr><th scope="col">证券</th>{tab !== 'position' ? <th scope="col">{tab === 'deal' ? '成交编号 / 委托编号' : '委托编号'}</th> : null}
              {directAccount && tab === 'order' ? <><th scope="col">委托状态</th><th scope="col" className="num-col">在挂数量</th><th scope="col" className="num-col">成交均价</th><th scope="col">状态说明</th></> : null}
              {recordsOnly && directAccount ? <th scope="col">策略归属</th> : null}
              {columns[tab].map(([key, label]) => <th scope="col" key={key} className={NUM_COLS.has(key) ? 'num-col' : undefined}>{label}</th>)}
            </tr></thead><tbody>{records.slice(pageIndex * 50, (pageIndex + 1) * 50).map((row, index) => <tr key={`${tab}-${pageIndex}-${index}`}><RowIdentity row={row} kind={tab} names={data.security_names} />
              {directAccount && tab === 'order' ? <><td><span className="trade-state-badge" data-state={String(row.fields.normalized_status?.value ?? 'unknown')}>{orderStates[String(row.fields.normalized_status?.value)] ?? '待核实'}</span></td>
                <td className="num-col">{fieldText(row.fields.working_quantity)}</td><td className="num-col">{fieldText(row.fields.average_fill_price, false, false, true)}</td><td>{fieldText(row.fields.status_message)}</td></> : null}
              {recordsOnly && directAccount && tab !== 'position' ? <td>{runFor(row, tab) ?? '未匹配'}</td> : null}
              {columns[tab].map(([key]) => {
                const field = resolveField(row, tab, key)
                const cellPnl = PNL_COLS.has(key) ? fieldPnlClass(field) : undefined
                const cellCls = [NUM_COLS.has(key) ? 'num-col' : '', cellPnl ? `${cellPnl} pnl-signed` : ''].filter(Boolean).join(' ') || undefined
                return <td key={key} className={cellCls} title={field?.reason ?? undefined}>{fieldText(field, key === 'side', ['market_value', 'position_profit', 'float_profit', 'amount'].includes(key), ['cost_price', 'price', 'average_fill_price'].includes(key), key === 'direction')}</td>
              })}</tr>)}</tbody></table></div>}
        {group.status === 'complete' && records.length ? <div className="account-actions" aria-label="账户明细分页"><span>{records.length} 条记录 · 第 {pageIndex + 1} / {pages} 页</span><button disabled={pageIndex === 0} onClick={() => setPage(pageIndex - 1)}>上一页</button><button disabled={pageIndex + 1 === pages} onClick={() => setPage(pageIndex + 1)}>下一页</button></div> : null}
      </article> : null}
      <details className="compact-details"><summary>交易日</summary><p>券商交易日：{fieldText(data.trade_date)}。</p></details>
  </> : null
  return <section className="workspace-page account-workspace">
    <header className="page-heading account-page-heading"><h1>{labels.title}</h1>{accountStatus(false)}</header>
    {query.isError ? <p role="alert">{query.error.message}{data ? ' · 保留上次成功结果' : ''}</p> : null}
    {!readEnabled && latest ? <p role="status">{capability.reason ?? '账户读取当前不可用'}。当前显示已读取的账户结果。</p> : null}
    {data ? <>
      {data.status === 'unavailable' || publication?.state === 'degraded' ? <p role="status" className="account-status-banner">{data.reason}</p> : null}
      {recordsOnly ? recordsContent : <WorkspaceDock layoutId="account" primaryTitle="资金" secondaryTitle="持仓、委托与成交" side="below"
        primary={fundsContent} secondary={recordsContent} />}
    </> : null}
  </section>
}
