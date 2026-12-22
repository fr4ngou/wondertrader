import { WorkspaceDock } from './WorkspaceDock'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import SourceHistoryStatus from '../components/SourceHistoryStatus'
import { Keyboard, RefreshCw, Star } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { fetchMarketChart, fetchMarketQuote, INTERACTIVE_STATUS_TIMEOUT_MS } from '../api'
import { MarketCandlestickChart } from '../components/MarketCandlestickChart'
import { ChartHistoryTrack } from '../components/ChartHistoryTrack'
import type { Capabilities } from './IndependentApp'
import PersonalWatchlist, { useSecurityIdentity } from './PersonalWatchlist'
import { accountFills, heldAccountSymbols } from './marketAccountFacts'
import { useAccountReadView } from './useAccountReadView'
import { useWorkspaceAccess } from './workspaceAccess'
import { LastUpdate } from './LastUpdate'
import { useReadRefresh } from './useReadRefresh'
import { usePersonalWatchlist } from './usePersonalWatchlist'
import { sourceChartDate, sourceCurrentDayNotice } from '../sourceChartPresentation'
import type { MarketChartPeriod } from '../types'
import { absoluteChinaTime } from '../components/RelativeTime'
import { keyboardRange, presetRange } from '../observation/dates'
import type { Range } from '../observation/types'
import './market-workspace.css'

const minuteRanges = [[5, '最近5分钟'], [15, '最近15分钟'], [30, '最近30分钟']] as const
const tradingDayRanges = [[1, '最近交易日'], [5, '近 5 个交易日'], [20, '近 20 个交易日']] as const
const calendarRanges = [
  ['d5', '近 5 日'], ['w1', '最近7天'], ['m1', '1个月'], ['m3', '近 3 月'],
  ['y1', '1年'], ['y2', '2年'], ['y3', '3年'],
] as const
type MinuteWindow = { scope: string; latest: number; end: number; minutes: number }
const minuteMs = 60_000
const periods = [['1m', '1分K'], ['5m', '5分K'], ['1d', '日线'], ['1w', '周线'], ['1mo', '月线']] as const
type ChartView = MarketChartPeriod | 'timeline'
const canonical = (value: string) => /^\d{6}\.(SH|SZ|BJ)$/.test(value.trim().toUpperCase()) ? value.trim().toUpperCase() : ''

export default function MinuteWorkspace({ capability, capabilityPending = false, accountCapability, watchlistCapability, initialSearch = '' }: {
  capability: Capabilities['features'][string]; capabilityPending?: boolean; accountCapability?: Capabilities['features'][string]; watchlistCapability?: unknown; searchCapability?: unknown; initialSearch?: string
}) {
  const navigate = useNavigate()
  const watchlist = usePersonalWatchlist(watchlistCapability)
  const account = useAccountReadView(accountCapability)
  const { directAccount, account: verifiedAccount, accountGeneration } = useWorkspaceAccess()
  const positionGroup = account.data?.complete.position ?? account.data?.current.groups.position
  const heldScope = directAccount
    ? (verifiedAccount?.scope_id ? `direct:${accountGeneration}:${verifiedAccount.scope_id}` : '')
    : (accountCapability?.available !== false ? 'legacy' : '')
  const currentHeld = useMemo(() => heldAccountSymbols(positionGroup), [positionGroup])
  const lastHeldRef = useRef<{ scope: string; symbols: string[] }>({ scope: '', symbols: [] })
  const held = useMemo(() => {
    if (!heldScope) {
      lastHeldRef.current = { scope: '', symbols: [] }
      return []
    }
    if (positionGroup?.status === 'complete') {
      lastHeldRef.current = { scope: heldScope, symbols: currentHeld }
      return currentHeld
    }
    return lastHeldRef.current.scope === heldScope ? lastHeldRef.current.symbols : []
  }, [heldScope, positionGroup?.status, currentHeld])
  const positionPrevious = account.data?.current.groups.position.status === 'unavailable' && positionGroup?.status === 'complete'
  const heldTime = positionPrevious && positionGroup?.observed_at
    ? absoluteChinaTime(positionGroup.observed_at) : undefined
  const proxy = capability.source === 'qmt_proxy'
  const firstSymbol = watchlist.symbols[0] ?? held[0] ?? (proxy && capability.available ? '000300.SH' : '')
  const [defaultSymbol, setDefaultSymbol] = useState('')
  useEffect(() => {
    // 晚到自选只补默认图表，不导航、不覆盖搜索草稿；移出也保留当前图。
    if (!initialSearch.trim() && !defaultSymbol && firstSymbol) setDefaultSymbol(firstSymbol)
  }, [initialSearch, firstSymbol, defaultSymbol])
  const symbol = initialSearch.trim() ? canonical(initialSearch) : defaultSymbol
  const identity = useSecurityIdentity(symbol)
  const [requestedView, setView] = useState<ChartView>('1d')
  const availablePeriods = useMemo(() => {
    const declared = capability.periods?.filter((value): value is MarketChartPeriod => periods.some(([period]) => value === period))
    return declared?.length ? declared : periods.map(([value]) => value)
  }, [capability.periods])
  const requestedPeriod = requestedView === 'timeline' ? '1m' : requestedView
  const period = availablePeriods.includes(requestedPeriod) ? requestedPeriod
    : availablePeriods.includes('1d') ? '1d' : availablePeriods[0]
  const view = period === '1m' && (requestedView === 'timeline' || requestedPeriod !== period) ? 'timeline' : period
  const [dateSelection, setDateSelection] = useState<{ range: Range; preset?: string }>()
  const [minuteRange, setMinuteRange] = useState<typeof minuteRanges[number][0]>(30)
  const [minuteSelection, setMinuteSelection] = useState<MinuteWindow>()
  const [tradingDays, setTradingDays] = useState<typeof tradingDayRanges[number][0]>(1)
  const [minutePages, setMinutePages] = useState<{ scope: string; cursors: string[] }>()
  const sourceSeconds = capability.timeout_seconds
  const timeoutMs = typeof sourceSeconds === 'number' && Number.isFinite(sourceSeconds) && sourceSeconds > 0 && sourceSeconds <= 30
    ? sourceSeconds * 1000 + 700 : INTERACTIVE_STATUS_TIMEOUT_MS
  const intraday = period === '1m' || period === '5m'
  const qmtMinutes = proxy && intraday
  const requestedDays = view === 'timeline' ? 1 : tradingDays
  const today = sourceChartDate(new Date().toISOString())
  const scope = `${symbol}:${period}`
  const pageScope = `${symbol}:${view}:${requestedDays}`
  const cursors = minutePages?.scope === pageScope ? minutePages.cursors : []
  const activeMinute = minuteSelection?.scope === scope ? minuteSelection : undefined
  const minutes = activeMinute?.minutes ?? minuteRange
  const range = dateSelection?.range
  const before = qmtMinutes ? cursors.at(-1)
    : intraday ? activeMinute && activeMinute.end < activeMinute.latest ? new Date(activeMinute.end).toISOString() : undefined
    : range && `${range.end}T23:59:59+08:00`
  const limit = qmtMinutes ? undefined
    : intraday ? Math.ceil(minutes / (period === '5m' ? 5 : 1)) : period === '1d' && !range ? 60 : 2000
  const queryRange = qmtMinutes ? { tradingDays: requestedDays }
    : intraday ? undefined : range ? { fromDate: range.start } : period === '1d' ? undefined : { dailyLimit: 60 }
  const chart = useQuery({ queryKey: ['independent-market-chart', symbol, period, limit, before, queryRange],
    queryFn: ({ signal }) => fetchMarketChart(symbol, period, undefined, signal, limit, before, timeoutMs, queryRange),
    enabled: Boolean(symbol) && !capabilityPending, staleTime: intraday ? 15_000 : 60_000, retry: false, refetchOnWindowFocus: false,
    refetchInterval: qmtMinutes && requestedDays === 1 && !before ? 60_000 : false })
  const snapshot = useQuery({
    queryKey: ['qmt-market-snapshot', symbol],
    queryFn: ({ signal }) => fetchMarketQuote(symbol, signal),
    enabled: Boolean(symbol && proxy && capability.available),
    refetchInterval: 3_000, retry: false,
  })
  const quote = snapshot.data?.quote
  const bundle = chart.data
  const archive = useQuery({ queryKey: ['market-chart-archive', symbol],
    queryFn: ({ signal }) => fetchMarketChart(symbol, '1d', undefined, signal, 1, undefined, timeoutMs, { archiveBounds: true, preview: true }),
    enabled: !!symbol && !!bundle?.native_source && capability.available === true && availablePeriods.includes('1d'),
    staleTime: 600_000, retry: false, refetchOnWindowFocus: false })
  const archiveWindow = archive.data?.archive_window
  const coverage = archiveWindow ? { start: sourceChartDate(archiveWindow.from_at), end: sourceChartDate(archiveWindow.to_at) } : undefined
  const displayedBundle = useMemo(() => {
    const last = bundle?.candles.at(-1)
    if (!intraday || qmtMinutes || !bundle || !last) return bundle
    const cutoff = Date.parse(last.occurred_at) - minutes * minuteMs
    const candles = bundle.candles.filter(candle => Date.parse(candle.occurred_at) > cutoff)
    return candles.length === bundle.candles.length ? bundle : { ...bundle, candles }
  }, [bundle, intraday, qmtMinutes, minutes])
  const { busy: chartBusy, refresh } = useReadRefresh(chart)
  const busy = capabilityPending || chartBusy
  const dealGroup = account.data?.complete.deal ?? account.data?.current.groups.deal
  // 批次时间和新鲜度变化不影响成交点，沿用 React Query 共享的明细数组。
  const dealRows = dealGroup?.status === 'complete' ? dealGroup.rows : undefined
  const fills = useMemo(() => accountFills(dealRows, symbol), [dealRows, symbol])
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      const target = event.target instanceof Element ? event.target : null
      if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing || target?.closest('input,textarea,select,[contenteditable="true"]')) return
      const requested = ({ d: '1d', w: '1w', m: '1mo' } as const)[event.key.toLowerCase() as 'd' | 'w' | 'm']
      if (requested && availablePeriods.includes(requested)) { event.preventDefault(); setView(requested) }
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [availablePeriods])
  const last = displayedBundle?.data_available ? displayedBundle.candles.at(-1) : undefined
  const prior = displayedBundle?.candles.at(-2)
  const change = quote ? quote.previous_close ? (quote.last_price / quote.previous_close - 1) * 100 : undefined
    : last && prior && prior.close !== 0 ? (last.close / prior.close - 1) * 100 : undefined
  const price = (value?: number | null) => value?.toLocaleString('zh-CN', { maximumFractionDigits: 3 }) ?? '—'
  const type = identity.data?.security_type
  const present = watchlist.symbols.includes(symbol)
  const isHeld = held.includes(symbol)
  const first = displayedBundle?.first_source_at ?? displayedBundle?.candles[0]?.occurred_at
  const actualWindow = first && last ? { start: sourceChartDate(first), end: sourceChartDate(last.occurred_at) } : undefined
  const visibleWindow = intraday ? actualWindow : bundle?.source_bar_count === 2000 ? actualWindow : range ?? actualWindow
  const minuteWindow = bundle?.minute_window
  const earlier = minuteWindow?.previous_before
  const canExpandRange = qmtMinutes && view !== 'timeline' && !before && tradingDays < 20
  function selectTradingDays(days: typeof tradingDayRanges[number][0]) {
    setTradingDays(days)
    setMinutePages(undefined)
  }
  function expandMinuteRange() {
    if (busy || !canExpandRange || !minuteWindow) return false
    const next = tradingDayRanges.find(([days]) => days > tradingDays)
    if (!next) return false
    selectTradingDays(next[0])
    return true
  }
  function changeMinutePage(direction: 'earlier' | 'later') {
    if (busy) return
    if (direction === 'earlier' && earlier && earlier !== before) {
      setMinutePages({ scope: pageScope, cursors: [...cursors, earlier] })
    } else if (direction === 'later' && cursors.length) {
      setMinutePages({ scope: pageScope, cursors: cursors.slice(0, -1) })
    }
  }
  function navigateChart(key: string) {
    if (qmtMinutes) {
      if (key === 'End') setMinutePages(undefined)
      else if (key === 'ArrowLeft') changeMinutePage('earlier')
      else if (key === 'ArrowRight') changeMinutePage('later')
      else return false
      return true
    }
    if (key === 'End') {
      if (intraday) setMinuteSelection(undefined)
      else if (dateSelection?.preset) {
        setDateSelection({ preset: dateSelection.preset, range: presetRange(dateSelection.preset, today) })
      } else setDateSelection(undefined)
      return true
    }
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(key)) return false
    if (intraday && (last || activeMinute)) {
      const latest = activeMinute?.latest ?? Date.parse(last!.occurred_at)
      const end = activeMinute?.end ?? latest
      const step = period === '5m' ? 5 : 1
      const next = key === 'ArrowUp' ? Math.max(step, Math.floor(minutes * .8))
        : key === 'ArrowDown' ? Math.min(2000 * step, Math.max(minutes + 1, Math.ceil(minutes * 1.25))) : minutes
      const delta = key === 'ArrowLeft' ? -step * minuteMs : key === 'ArrowRight' ? step * minuteMs : 0
      setMinuteSelection({ scope, latest, end: Math.min(latest, end + delta), minutes: next })
    } else if (visibleWindow) {
      const next = keyboardRange(key, visibleWindow, { start: coverage?.start ?? visibleWindow.start, end: today })
      if (next && (next.start !== visibleWindow.start || next.end !== visibleWindow.end)) {
        setDateSelection({ range: next })
      }
    }
    return true
  }
  function open(selected: string) { navigate(`/market?${new URLSearchParams({ search: selected })}`) }
  return <section className="market-workspace" aria-label="证券行情">
    <WorkspaceDock layoutId="market" primaryTitle="证券行情" secondaryTitle="自选证券" side="left" secondaryWidth={250}
      secondary={<PersonalWatchlist model={watchlist} held={held} heldTime={heldTime} selected={symbol} onView={open} ready={!busy}
        dailySupported={availablePeriods.includes('1d')} timeoutMs={timeoutMs} />}
      primary={<article className="market-instrument">
      <header className="market-instrument-header"><div className="market-instrument-title">
        <h1>{identity.data?.name ?? (symbol || '行情')}</h1><code>{symbol}</code>
        {type ? <span>{type === 'etf' ? 'ETF' : type === 'index' ? '指数' : '股票'}</span> : null}
      </div>
      {quote ? <LastUpdate at={quote.captured_at} /> : null}
      <button className="market-star" type="button" disabled={!symbol || !watchlist.canEdit || !present && watchlist.full}
        aria-pressed={present} onClick={() => void watchlist.toggle(symbol)}>
        <Star size={18} fill={present || isHeld ? 'currentColor' : 'none'} />{present ? '已加入自选' : isHeld ? watchlist.canEdit ? '收藏持仓标的' : '持仓已加入自选' : '加入自选'}</button></header>
      <div className="market-price-strip" aria-label={quote ? '行情快照' : '历史柱报价'}><div className={change === undefined ? '' : change >= 0 ? 'market-up' : 'market-down'}>
        <strong>{price(quote?.last_price ?? last?.close)}</strong><small>{quote
          ? snapshot.isError ? '上次快照' : quote.stale ? '行情延迟 · 上次快照' : '行情快照'
          : change === undefined ? '收盘价' : `${change >= 0 ? '+' : ''}${change.toFixed(2)}% · ${period === '1d' ? '较上一交易日' : period === '1w' ? '较上周' : period === '1mo' ? '较上月' : '较上一分钟'}`}</small></div>
        <dl><div><dt>开盘</dt><dd>{price(quote ? quote.open : last?.open)}</dd></div><div><dt>最高</dt><dd>{price(quote ? quote.high : last?.high)}</dd></div>
          <div><dt>最低</dt><dd>{price(quote ? quote.low : last?.low)}</dd></div><div><dt>成交量</dt><dd>{(quote ? quote.volume : last?.volume)?.toLocaleString('zh-CN', { maximumFractionDigits: 0 }) ?? '—'}
          {quote ? ' 股/份' : last?.volume != null ? bundle?.native_source?.volume_unit === 'share' ? ' 股' : bundle?.native_source?.volume_unit === 'lot' ? ' 手' : '' : ''}</dd></div>
          {quote ? <><div><dt>买一</dt><dd>{price(quote.bid_price_1)}</dd></div><div><dt>卖一</dt><dd>{price(quote.ask_price_1)}</dd></div></> : null}</dl>
      </div>
      <div className="market-controls"><div className="market-periods" aria-label="K 线周期">
        {availablePeriods.includes('1m') ? <button aria-pressed={view === 'timeline'} onClick={() => setView('timeline')}>分时</button> : null}
        {periods.filter(([value]) => availablePeriods.includes(value)).map(([value, label]) =>
          <button key={value} aria-pressed={view === value} onClick={() => setView(value)}>{label}</button>)}</div>
        {qmtMinutes ? <div className="market-ranges" aria-label="交易日范围">
          {view === 'timeline' ? null : tradingDayRanges.map(([value, label]) =>
            <button key={value} aria-pressed={!before && tradingDays === value} onClick={() => selectTradingDays(value)}>{label}</button>)}
          <button disabled={busy || !earlier} onClick={() => changeMinutePage('earlier')}>更早</button>
          <button disabled={busy || !cursors.length} onClick={() => changeMinutePage('later')}>较新</button>
        </div> : intraday ? <div className="market-ranges" aria-label="分钟显示范围">
          {minuteRanges.map(([value, label]) => <button key={value} aria-pressed={!activeMinute && minuteRange === value}
            onClick={() => { setMinuteRange(value); setMinuteSelection(undefined) }}>{label}</button>)}
        </div> : <div className="market-ranges" aria-label="显示范围">
          {calendarRanges.map(([key, label]) => <button key={key} aria-pressed={dateSelection?.preset === key}
            onClick={() => setDateSelection({ preset: key, range: presetRange(key, today) })}>{label}</button>)}
        </div>}
        <button className="market-refresh" disabled={!symbol || busy} onClick={refresh}><RefreshCw size={15} />刷新</button>
        <details className="market-shortcuts"><summary><Keyboard size={15} /><span>快捷键</span></summary><div>/ 搜索 · D 日线 · W 周线 · M 月线<br />
          {qmtMinutes ? '图上滚轮缩放 · ←→ 翻页 · End 回到最近' : '聚焦图表后 ↑↓ 缩放 · ←→ 移动日期'}</div></details>
      </div>
      <div className="market-plot" aria-busy={busy} role="group"
        aria-label={qmtMinutes ? '行情图表，左右方向键翻页' : '行情图表，方向键缩放和移动日期'} tabIndex={symbol ? 0 : undefined}
        onPointerDown={event => { if (!(event.target instanceof Element && event.target.closest('button'))) event.currentTarget.focus({ preventScroll: true }) }}
        onWheel={event => { if (!last && event.deltaY > 0) expandMinuteRange() }}
        onKeyDown={event => {
          if (!event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && navigateChart(event.key)) event.preventDefault()
        }}>
        {!symbol ? <div className="market-choose">从顶部搜索，或选择左侧自选证券。</div>
          : chart.isError ? <div className="market-read-error" role="alert">{chart.error.message}{bundle ? ' · 当前保留上次结果' : ''}</div> : null}
        {symbol && (!chart.isError || bundle) ? <MarketCandlestickChart bundle={displayedBundle} loading={busy} visibleCount="all"
          intradayCandles={view !== 'timeline'} fills={fills} onNavigate={qmtMinutes ? undefined : navigateChart}
          onExpandRange={canExpandRange ? expandMinuteRange : undefined} /> : null}
        {coverage && visibleWindow ? <ChartHistoryTrack coverage={coverage} range={visibleWindow}
          label={intraday ? '日线归档 · 分钟图所在日期' : '日线归档'} /> : null}
        {archive.isError ? <small className="market-history-status">日线归档范围暂不可用</small> : null}
      </div>
      <footer className="market-data-footer"><span role="status">{busy ? '正在更新…' : last ? `数据截至 ${intraday ? absoluteChinaTime(last.occurred_at) : sourceChartDate(last.occurred_at)} · ${displayedBundle?.candles.length} 根` : minuteWindow ? '无已缓存 K 线' : '等待行情'}</span>
        {minuteWindow ? <span>所选交易日 {minuteWindow.first_day}{minuteWindow.last_day !== minuteWindow.first_day ? ` 至 ${minuteWindow.last_day}` : ''}</span> : null}
        {proxy && symbol && snapshot.data?.missing_reason ? <span>{snapshot.data.missing_reason}</span> : null}
        {proxy && symbol && snapshot.isError ? <span>QMT 报价暂时无法更新</span> : null}
        {bundle?.native_source ? <span>{bundle.native_source.transport === 'qmt_proxy' ? 'QMT Proxy · ' : ''}不复权
          {bundle.native_source.coverage === 'Partial' ? ' · 历史有缺口' : ''}</span> : null}
        {dealGroup?.status === 'complete' && last ? <span>{dealGroup.freshness === 'stale' && dealGroup.observed_at
          ? '成交数据延迟 · 原观测时间 ' + absoluteChinaTime(dealGroup.observed_at) : '买卖点来自账户已发布成交'}</span> : null}
        {last && sourceCurrentDayNotice(bundle?.native_source) ? <span>{sourceCurrentDayNotice(bundle?.native_source)}</span> : null}</footer>
      {bundle ? <SourceHistoryStatus bundle={bundle} /> : null}
    </article>} />
  </section>
}
