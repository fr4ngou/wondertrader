import { WorkspaceDock } from '../workspace/WorkspaceDock'
import { ObservationDock } from './ObservationDock'
import { useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { NavLink, useLocation, useSearchParams } from 'react-router-dom'
import brand from '../../config/project-branding.json'
import { getCatalog, getDefinition, getHistory, getSeries, read, requestDataRepair } from './api'
import { ObservationChart } from './ObservationChart'
import { DataAssets } from './DataAssets'
import { ObservationExports } from './ObservationExports'
import { ObservationDownload } from './ObservationDownload'
import { T2108Coverage, sourceTypeLabel, methodVersionLabel } from './T2108Coverage'
import { ReadNotice } from './ReadNotice'
import { FieldCoverage } from './FieldCoverage'
import { keyboardRange, latestRange, presetRange, presets } from './dates'
import { sourceChartDate } from '../sourceChartPresentation'
import { ChartHistoryTrack } from '../components/ChartHistoryTrack'
import { hasPublishedRange, boardDatasets, defaultMetric, selectableBoard, selectableCatalog } from './presets'
import {statusLabel,sourceLabel,failureLabel,displayedUnit,displayedPrimary,automaticUpdateLabel,localSchedulerLabel,frequencyLabel,repairInputLabel} from './presentation'
import type { Catalog, DataRepair, Definition, Range, Row, Series, WtRepairPhase } from './types'
import './observation.css'
import { exactObservationValue, observationNumber, observationDisplayUnit } from './numbers'
import { MarketObservationGroup, groupedBoard, groupDateDomain } from './MarketObservationGroup'
import { ExecutiveWeeklyChart, isExecutiveNet, isShareholderNet } from './ExecutiveWeeklyChart'

const value = (v: unknown, key?: string) => key === 'source_kind' ? sourceTypeLabel(v) : key === 'method_version' ? methodVersionLabel(v) : typeof v === 'number' ? new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 4 }).format(v) : v == null ? '不可用' : String(v)
function Message({ children, retry }: { children: ReactNode; retry?: () => void }) {
  return <div className="observation-message" role="status"><p>{children}</p>{retry && <button onClick={retry}>重新读取</button>}</div>
}

type UpdateStatus = {
  scheduler: {
    enabled: boolean; state?: string; last_heartbeat?: string | null
    ant_bse_pb_enabled?: boolean; ant_indices_enabled?: boolean; ant_macro_enabled?: boolean
  }
  process?: { state: string; label: string; error?: string | null }
  schedule?: { timezone: string; times: string[] } | null
  runs?: { status: string; completed_at: string; execution_mode?: string; operation?: string; date?: string;
    error_code?: string; sources?: { source_id: string; status: string; latest_period?: string;
      loaded_period?: string; error_code?: string }[] }[]
  data_repair?: DataRepair | null
  data_repair_available?: boolean
}

const repairActive = (job?: DataRepair | null) => job?.state === 'queued' || job?.state === 'running'
const repairStates = { queued: '等待补齐', running: '正在补齐', complete: '补齐完成', partial: '仍有缺口', failed: '检查失败' }
const repairItemStates = { pending: '等待检查', checking: '检查覆盖', repairing: '正在补齐',
  complete: '覆盖通过', missing: '仍有缺口', observer_scheduled: '观衡定时采集', waiting_for_wt: '观衡定时采集', waiting_for_wt_repair: '等待 WT 数据' }
const wtRepairPhases: Record<WtRepairPhase, string> = {
  price_first: 'WT 正在更新日线价格',
  inputs: 'WT 正在准备定日原始数据',
  gap_plan: 'WT 正在核对历史缺口',
  gap_requests: 'WT 正在补采历史数据',
  readback: 'WT 正在读取补采结果',
  quality: 'WT 正在校验数据覆盖',
  native: 'WT 正在生成日线归档',
  prices: 'WT 正在整理价格归档',
  snapshot: 'WT 正在生成数据快照',
  publishing: 'WT 正在发布数据快照',
  retry_wait: 'WT 正在等待重试',
}
const updateKey = ['observation', 'updates'] as const

function DataRepairControl({ status, pinned }: { status?: UpdateStatus; pinned?: string }) {
  const client = useQueryClient()
  const [hovered, setHovered] = useState(false)
  const [opened, setOpened] = useState(false)
  const repair = useMutation({
    mutationFn: () => requestDataRepair(),
    onSuccess: job => client.setQueryData<UpdateStatus>(updateKey, previous => previous && { ...previous, data_repair: job }),
    onSettled: () => client.invalidateQueries({ queryKey: updateKey }),
  })
  const job = status?.data_repair
  const jobActive = repairActive(job)
  const jobId = job?.id
  const jobState = job?.state
  useEffect(() => {
    if (!pinned && jobId && (jobState === 'complete' || jobState === 'partial')) {
      void client.invalidateQueries({ queryKey: ['observation', 'catalog', undefined], exact: true })
    }
  }, [client, jobId, jobState, pinned])
  if (!job && !status?.data_repair_available) return null
  const wtItems = job?.items.filter(item => item.state !== 'observer_scheduled' && item.state !== 'waiting_for_wt') ?? []
  const legacyDirectOnly = jobState === 'partial' && !!job?.items.some(item => item.state === 'waiting_for_wt')
    && wtItems.every(item => item.state === 'complete')
  const displayState = legacyDirectOnly ? 'complete' : jobState
  const checked = wtItems.filter(item => item.state === 'complete' || item.state === 'missing').length
  const upstream = job?.wt_receipt?.state
  const phase = job?.wt_receipt?.phase
  return <div className="observation-repair">
    <button type="button" onClick={() => repair.mutate()} disabled={!!pinned || !status?.data_repair_available || jobActive || repair.isPending}>检查并补齐</button>
    <div className="observation-repair-popover" onPointerEnter={event => {
      if (event.pointerType === 'mouse') setHovered(true)
    }} onPointerLeave={() => setHovered(false)} onKeyDown={event => {
      if (event.key === 'Escape') { setOpened(false); setHovered(false) }
    }}>
      <button type="button" aria-expanded={hovered || opened} aria-controls="observation-repair-list"
        onClick={() => setOpened(!opened)}>{displayState ? repairStates[displayState] : '补齐进度'}</button>
      <div id="observation-repair-list" className="observation-repair-list" hidden={!hovered && !opened}>
        {job && displayState && <><strong>{repairStates[displayState]} · {checked}/{wtItems.length} 项 WT 来源</strong>
          {wtItems.length > 0 && <progress value={checked} max={wtItems.length} aria-label="已检查 WT 来源" />}
          {job.wt_request && <p role="status">{upstream === 'running' && jobActive ? (phase && wtRepairPhases[phase]) || 'WT 正在补采' : upstream === 'published' ? (jobActive ? 'WT 已发布，正在核对覆盖' : '已核对 WT 本轮发布') :
            upstream === 'failed' ? 'WT 补采失败，保留已发布数据' : jobActive ? '等待 WT 接收' : 'WT 回执已超时'}</p>}
          {job.reason && <p>{failureLabel(job.reason)}</p>}
          <ul>{job.items.map(item => <li key={item.source_id}>
            <div className="observation-repair-row">
              <span>{sourceLabel(item.source_id, item.source_id)}</span><span title={item.reason ? failureLabel(item.reason) : undefined}>
                {repairItemStates[item.state]}{item.missing_count ? ` · 缺 ${item.missing_count} 日` : ''}
              </span>
            </div>
            {!!item.inputs?.length && <ul className="observation-repair-inputs">{item.inputs.map(input =>
              <li key={input.id} className="observation-repair-row">
                <div>
                  <span>{repairInputLabel(input.id)}</span>
                  <small className="observation-repair-dates">
                    {input.first_missing === input.last_missing ? input.first_missing : `${input.first_missing} 至 ${input.last_missing}`}
                  </small>
                </div>
                <span>缺 {input.missing_count} 日</span>
              </li>)}</ul>}
          </li>)}</ul>
        </>}
        {!status?.data_repair_available && <p>补齐服务暂不可用。</p>}
      </div>
    </div>
    {repair.isError && <small role="alert">{repair.error.message}</small>}
  </div>
}

export default function ObservationShell({ appearance, embedded = false }: { appearance?: ReactNode; embedded?: boolean }) {
  const [search] = useSearchParams(); const pinned = search.get('snapshot_id') || undefined
  const catalog = useQuery({ retry: false, queryKey: ['observation', 'catalog', pinned], queryFn: ({ signal }) => getCatalog(signal, pinned), select: selectableCatalog, refetchInterval: pinned ? false : 60000 })
  const runtime = useQuery({ retry: false, queryKey: updateKey, queryFn: ({ signal }) => read<UpdateStatus>('updates', {}, signal),
    refetchInterval: query => repairActive(query.state.data?.data_repair) ? 2000 : 60000 })
  const runtimeData=runtime.data
  const latestRun=runtimeData?.runs?.find(run=>run.execution_mode==='scheduled')
  const location = useLocation(); const remote = import.meta.env.VITE_OBSERVATION_ONLY === 'true'
  const path = location.pathname; const tab = path.endsWith('/data') ? 'data' : path.endsWith('/quality') ? 'quality' : path.endsWith('/api') ? 'api' : 'boards'
  return <div className="guanheng">
    <aside className="observation-sidebar"><NavLink className="observation-brand" to="/observation">{brand.short_name}<small>{brand.display_name}</small></NavLink>
      {!remote && <><a href="/dashboard">总览</a><a href="/market">行情</a></>}
      <NavLink className="observation-current" to="/observation">市场观察</NavLink>
      {!remote && <><a href="/strategies">策略</a><a href="/orders">交易记录</a><a href="/operations">系统状态</a></>}
      <div className="observation-sidebar-note">行情与市场观察<br />交易执行保持隔离</div>
    </aside>
    <main className="observation-workspace">{appearance ? <div className="observation-appearance">{appearance}</div> : null}<header className="observation-page-heading"><div>{embedded ? <h1>市场观察</h1> : <><span className="observation-eyebrow">市场观察</span><h1>衡量市场的位置与变化</h1></>}</div><details className="observation-auto"><summary>{runtime.isError ? '自动更新状态暂不可用' : runtime.isPending ? '正在检查更新状态…' : automaticUpdateLabel(runtimeData?.scheduler,latestRun?.status)}</summary><small>{runtimeData && <>{localSchedulerLabel(runtimeData.process)}<br /></>}{runtimeData?.schedule ? `${runtimeData.schedule.times.join(' / ')} · ${runtimeData.schedule.timezone==='Asia/Shanghai'?'北京时间':runtimeData.schedule.timezone}` : '更新时刻配置暂不可用'}{runtimeData?.scheduler?.last_heartbeat && <><br />最近心跳：{new Date(runtimeData.scheduler.last_heartbeat).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}</>}{catalog.data && <><br />数据发布：{new Date(catalog.data.published_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}</>}</small></details></header>
      <nav className="observation-tabs" aria-label="市场观察页面">{[['boards', '', '看板'], ['data', '/data', '指标说明'], ['quality', '/quality', '更新与缺口'], ['api', '/api', '导出']].map(([id, suffix, label]) => <NavLink key={id} className={tab === id ? 'active' : ''} to={'/observation' + suffix + location.search}>{label}</NavLink>)}</nav>
      <ReadNotice label="更新状态" query={runtime} />
      {!remote && <DataRepairControl status={runtimeData} pinned={pinned} />}
      <ReadNotice label="观察目录" query={catalog} />
      {!catalog.data ? catalog.isPending ? <Message>正在读取观察数据目录…</Message> : null : <>
        {tab !== 'boards' && <p className="observation-note">数据发布于 {new Date(catalog.data.published_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}</p>}
        {tab === 'boards' && (catalog.data.datasets.length ? <Boards catalog={catalog.data} /> : <Message>观察目录已连接，当前尚无已接纳的数据集。请查看更新与缺口。</Message>)}
        {tab === 'data' && <DataAssets key={catalog.data.snapshot_id} catalog={catalog.data} />}
        {tab === 'quality' && <Quality catalog={catalog.data} schedule={runtimeData?.schedule} />}
        {tab === 'api' && <ObservationExports key={catalog.data.snapshot_id} catalog={catalog.data} />}
      </>}
    </main>
  </div>
}

function Boards({ catalog: source }: { catalog: Catalog }) {
  const catalog = { ...source, datasets: source.datasets.filter(hasPublishedRange) }
  const [search, setSearch] = useSearchParams()
  const available = boardDatasets(catalog)
  const multi = search.has('boards')
  const boards = catalog.boards.filter(board => selectableBoard(board.id) && available.some(item => item.board === board.id))
  const opened = [...new Set((search.get('boards') || '').split(','))].filter(id => boards.some(board => board.id === id))
  const linked = search.get('link_dates') !== '0'
  const [ranges, setRanges] = useState<Record<string, Range>>({})
  const change = (fn: (next: URLSearchParams) => void) => {
    const next = new URLSearchParams(search)
    fn(next)
    setSearch(next, { replace: true })
  }
  const toggle = (id: string) => change(next => next.set('boards',
    (opened.includes(id) ? opened.filter(board => board !== id) : [...opened, id]).join(',')))
  const currentBoard = available.find(item => item.id === search.get('metric'))?.board || catalog.preferences.default_board
  const initial = selectableBoard(currentBoard) ? currentBoard : boards[0]?.id
  if (!available.length) return <Message>当前看板尚无已发布的观察数据。可在「更新与缺口」查看各来源进度。</Message>
  const anchor = available.find(item => item.id === search.get('metric')) || available.find(item => item.board === (opened[0] || initial))
  const shared = search.get('start') && search.get('end') ? { start: search.get('start')!, end: search.get('end')! }
    : anchor && presetRange(search.get('preset') || anchor.default_preset || 'd30', anchor.coverage.end, anchor.coverage)
  const panels = opened.map(id => ({
    id, title: boards.find(board => board.id === id)!.label,
    content: <BoardPanel key={id} catalog={catalog} boardId={id} linkedRange={linked ? shared : ranges[id] || shared}
      onPanelRange={(range, preset) => linked ? change(next => {
        next.set('start', range.start); next.set('end', range.end); next.set('preset', preset)
      }) : setRanges(previous => ({ ...previous, [id]: range }))} />,
  }))
  return <>
    <div className="observation-multi-tools">
      <button type="button" aria-pressed={multi} onClick={() => change(next => {
        if (multi) { next.delete('boards'); next.delete('link_dates') }
        else next.set('boards', initial || '')
      })}>{multi ? '多看板 · 已开启' : '多看板'}</button>
      {multi && <button type="button" aria-pressed={linked} onClick={() => change(next => next.set('link_dates', linked ? '0' : '1'))}>日期联动</button>}
    </div>
    {multi ? <>
      <div className="observation-board-nav" aria-label="选择看板">{boards.map(board =>
        <button key={board.id} type="button" aria-pressed={opened.includes(board.id)} onClick={() => toggle(board.id)}>
          {board.label}<EventBadge catalog={catalog} board={board.id} />
        </button>)}</div>
      {panels.length ? <ObservationDock panels={panels} onClose={toggle} /> : <Message>点选上方看板开始观察。</Message>}
    </> : <BoardPanel catalog={catalog} />}
  </>
}

function EventBadge({ catalog, board }: { catalog: Catalog; board: string }) {
  const status = catalog.recent_events?.[board]
  if (!status) return null
  const title = status.events.map(event => event.date + ' ' + event.label).join('；')
  return status.events.length ? <span className="observation-event-badge" title={title} aria-label={'近五个交易日事件：' + title}>●</span>
    : status.state === 'incomplete' ? <span className="observation-event-pending" title="最近五个交易日的事件数据待更新">待更新</span> : null
}

function BoardPanel({ catalog, boardId, linkedRange, onPanelRange }: {
  catalog: Catalog; boardId?: string; linkedRange?: Range; onPanelRange?: (range: Range, preset: string) => void
}) {
  const [search, setSearch] = useSearchParams()
  const [panelMetric, setPanelMetric] = useState<string>()
  const [panelParams, setPanelParams] = useState<Record<string, string>>({})
  const settings = boardId ? new URLSearchParams(panelParams) : search
  const requested = boardId ? panelMetric || defaultMetric(catalog, boardId) : search.get('metric') || defaultMetric(catalog,catalog.preferences.default_board)
  const available = boardDatasets(catalog)
  const requestedBoard = catalog.datasets.find(d => d.id === requested)?.board
  const dataset = available.find(d => d.id === requested) || available.find(d=>d.id===defaultMetric(catalog,requestedBoard || catalog.preferences.default_board)) || available[0]
  const [detail, setDetail] = useState('rows')
  const focus = settings.get('focus') || 'both'; const mode = settings.get('mode') || 'fixed_base'; const activity = settings.get('activity') || 'all'
  const [futuresMatrix, setFuturesMatrix] = useState(true)
  const weeklyExecutive = isExecutiveNet(dataset.id)
  const defaultPreset = weeklyExecutive ? 'all' : dataset.default_preset || 'd30'
  const coverage = !weeklyExecutive && groupedBoard(dataset.board) ? groupDateDomain(catalog, dataset.board, dataset.coverage) : dataset.coverage
  const today = sourceChartDate(new Date().toISOString())
  const dateDomain = { start: coverage.start, end: today }
  const selectedPreset = settings.get('preset') || (linkedRange || settings.get('start') ? '' : defaultPreset)
  const range = linkedRange || (isShareholderNet(dataset.id) && selectedPreset === 'all' ? presetRange('all', coverage.end, coverage)
    : settings.get('start') && settings.get('end') ? { start: settings.get('start')!, end: settings.get('end')! }
    : presetRange(selectedPreset || defaultPreset, coverage.end, coverage))
  const segments = (settings.get('segments') || 'main').split(',').filter(item=>['main','chinext','star'].includes(item))
  if (!segments.length) segments.push('main')
  const multipleSegments = settings.get('segment_mode')==='multiple' || !settings.has('segment_mode') && segments.length>1
  const parameters = { window: settings.get('window') || (dataset.board === 'spread' ? '756' : '20'), k: settings.get('k') || '2', method: settings.get('method') || 'sma', pcr_type: settings.get('pcr_type') || 'oi', ...(dataset.board==='breaknet'?{segments:segments.join(',')}:{}) }
  const definition = useQuery({ retry: false, queryKey: ['observation', 'definition', dataset.id, catalog.snapshot_id, dataset.dataset_version], queryFn: ({ signal }) => getDefinition(dataset.id, catalog.snapshot_id, signal) })
  const history = useQuery({ retry: false, queryKey: ['observation', 'history', dataset.id, catalog.snapshot_id, dataset.dataset_version], queryFn: ({ signal }) => getHistory(dataset.id, catalog.snapshot_id, signal) })
  const series = useQuery({ retry: false, queryKey: ['observation', 'series', dataset.id, catalog.snapshot_id, dataset.dataset_version, range, parameters], queryFn: ({ signal }) => getSeries(dataset.id, catalog.snapshot_id, { ...range, ...parameters }, signal) })
  const updateRange = (next: Range, preset = '') => {
    if (onPanelRange) { onPanelRange(next, preset); return }
    const nextSearch = new URLSearchParams(search); nextSearch.set('metric', dataset.id); nextSearch.set('start', next.start); nextSearch.set('end', next.end); nextSearch.set('preset', preset)
    setSearch(nextSearch, { replace: true })
  }
  const select = (id: string) => {
    if (boardId) { setPanelMetric(id); setPanelParams({}); setDetail('rows'); return }
    const next=available.find(item=>item.id===id)!
    const outside=range.end<next.coverage.start || range.start>next.coverage.end
    const openWeekly = isExecutiveNet(next.id) && (!weeklyExecutive || next.id !== dataset.id && isShareholderNet(next.id))
    const preset = openWeekly ? 'all' : outside ? next.default_preset || 'd30' : selectedPreset
    const nextRange = openWeekly || outside ? presetRange(preset, next.coverage.end, next.coverage) : range
    setSearch({ metric:id,start:nextRange.start,end:nextRange.end,preset,...(search.get('snapshot_id') ? {snapshot_id:search.get('snapshot_id')!} : {}) })
    setDetail('rows')
  }
  const changeParameters = (values: Record<string,string>) => {
    if (boardId) { setPanelParams(previous => ({ ...previous, ...values })); return }
    const next = new URLSearchParams(search); next.set('metric', dataset.id)
    Object.entries(values).forEach(([key,input])=>next.set(key,input)); setSearch(next, { replace: true })
  }
  const parameter = (key:string,input:string) => changeParameters({[key]:input})
  const selectSegments = (selected:string[], multiple=multipleSegments) => changeParameters({
    segments:['main','chinext','star'].filter(id=>selected.includes(id)).join(','),segment_mode:multiple?'multiple':'single'})
  const simpleChoices = dataset.board==='pb' || dataset.board==='valuation'
  const originalDefinition = series.data?.definition || definition.data?.definition
  const d = useMemo(()=> {
    if (!originalDefinition) return originalDefinition
    if (dataset.board==='valuation') return {...originalDefinition,label:dataset.label,
      lines:[...originalDefinition.lines.filter(line=>line.key===originalDefinition.primary_field),
        {key:'marketcap_trillion',name:'全A总市值',unit:'万亿元',panel:'context',shown:true,color:'#d69a23',
          formula:'同日来源记录的沪深北全A总市值',reading:'读左侧万亿元轴，与右侧市值/GDP比例对照。'}],
      how_to_read:{purpose:'同时看全A总市值，以及它相当于上年全年GDP的多少。',
        signals:['蓝线是总市值/GDP，读右侧倍数轴。','金线是全A总市值，读左侧万亿元轴。','图上方直接列出同日市值、GDP和比例。'],
        boundary:'两条线使用不同单位，各自读对应的轴；图中只展示实际保存的观察日。'},
      term_notes:[{term:'市值/GDP',note:'股市总市值除以上年全年GDP。例如0.8倍就是80%。'},
        {term:'全A总市值',note:'沪深北所有A股的总市值，单位为万亿元。'}]}
    if (dataset.board==='pb') return {...originalDefinition,label:dataset.label,
      lines:originalDefinition.lines.filter(line=>['equal_pb','sse_reference'].includes(line.key))}
    return originalDefinition.board==='systemc' ? {...originalDefinition,label:dataset.label,
      lines:originalDefinition.lines.map(line=>line.key===originalDefinition.primary_field?{...line,name:dataset.label}:line)} : originalDefinition
  },[originalDefinition,dataset.label,dataset.board,simpleChoices])
  const hidden = settings.has('hidden') ? (settings.get('hidden') || '').split(',').filter(Boolean) : d?.lines.filter(line => line.shown === false).map(line => line.key) || []
  const shownLines = d?.lines.filter(line=>dataset.board!=='crossmarket' || mode!=='raw_panels' || ['hscei_rebased','a_rebased'].includes(line.key)) || []
  const primaryRows=d ? series.data?.rows.filter(row=>typeof row[d.primary_field]==='number') : undefined
  const last = primaryRows?.at(-1)
  const primaryLine=d?.lines.find(line=>line.key===d.primary_field)
  const primaryUnit=d&&primaryLine?displayedUnit(primaryLine,d,mode):d?.unit
  const shareholder = isShareholderNet(dataset.id)
  const primary = shareholder && typeof last?.net_amount_cny === 'number' ? -last.net_amount_cny
    : d && primaryRows ? displayedPrimary(d, primaryRows, mode) : undefined
  useEffect(()=>{
    if(boardId || d?.axis_type==='tenor')return
    const keydown=(event:KeyboardEvent)=>{
      const target=event.target
      if(event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        target instanceof Element && target.closest('input,select,textarea,[contenteditable]:not([contenteditable="false"]),[role="dialog"],.observation-plot,.observation-table-scroll'))return
      const next=keyboardRange(event.key,range,dateDomain)
      if(next){event.preventDefault();if(next.start!==range.start||next.end!==range.end)updateRange(next)}
    }
    window.addEventListener('keydown',keydown)
    return()=>window.removeEventListener('keydown',keydown)
  },[boardId,d?.axis_type,dateDomain.start,dateDomain.end,range.start,range.end,search])
  const eventRules = Array.isArray(d?.event_markers) ? undefined : d?.event_markers
  const Dock = boardId ? InlineBoard : WorkspaceDock
  return <>
    {!boardId && <div className="observation-board-nav">{catalog.boards.filter(board => selectableBoard(board.id) && available.some(item => item.board === board.id)).map((board, index) => <button key={board.id} className={dataset.board === board.id ? 'active' : ''} onClick={() => select(defaultMetric(catalog,board.id)!)}><small>{String(index + 1).padStart(2, '0')}</small>{board.label}<EventBadge catalog={catalog} board={board.id} /></button>)}</div>}
    <section className="observation-panel observation-controls">{simpleChoices ? dataset.board==='pb' && <div className="observation-metric-buttons" role="group" aria-label="观察内容">
      {available.filter(v=>v.board===dataset.board).map(v=><button type="button" key={v.id} aria-pressed={dataset.id===v.id} onClick={()=>select(v.id)}>{v.label}</button>)}
    </div> : <label>{dataset.board === 'etf_flow' ? '选择 ETF' : '查看指标'}<select aria-label={dataset.board === 'etf_flow' ? '选择 ETF' : '观察口径'} value={dataset.id} onChange={e => select(e.target.value)}>{available.filter(v => v.board === dataset.board).map(v => <option key={v.id} value={v.id}>{v.label}</option>)}</select></label>}
      {d?.axis_type !== 'tenor' ? <div className="observation-presets" role="group" aria-label="快捷日期">{presets.map(([key, label]) =>
        <button key={key} aria-pressed={selectedPreset === key} className={selectedPreset === key ? 'active' : ''}
          onClick={() => updateRange(presetRange(key, today, key==='all'?coverage:undefined), key)}>{label}</button>)}</div> : null}
      <span className="observation-note" aria-label="当前日期范围">{range.start} 至 {range.end}</span>
      <p className="observation-note">资料截至 {dataset.coverage.end}{dataset.board==='executive' && ' · 已披露资料，非盘中实时'}{d?.primary_coverage?.end && d.primary_coverage.end!==dataset.coverage.end && ` · 主指标截至 ${d.primary_coverage.end}`} {range.end<dataset.coverage.end && <button onClick={()=>updateRange(latestRange(range,selectedPreset,dataset.coverage,dateDomain),selectedPreset)}>查看最新数据</button>}</p>
    </section>
    <Dock layoutId="observation" primaryTitle="指标图" secondaryTitle="原始数据与原图" side="below"
      primary={<section className="observation-panel"><div className="observation-chart-title"><div><h2>{groupedBoard(dataset.board)?catalog.boards.find(board=>board.id===dataset.board)?.label:dataset.label}</h2><p className="observation-note">所选日期内 {series.data?.total ?? '…'} 条记录</p></div><div className="observation-last"><span>{shareholder ? '最新日可计价净减持' : primaryLine?.name}</span><strong title={last&&d?exactObservationValue(primary,primaryUnit):undefined}>{last && d ? (dataset.board==='breaknet' && typeof primary==='number'?new Intl.NumberFormat('zh-CN',{maximumFractionDigits:2}).format(primary):observationNumber(primary,primaryUnit)) : '—'} <small>{d && primaryLine ? observationDisplayUnit(displayedUnit(primaryLine,d,mode)) : ''}</small></strong><span>{last?.date}</span></div></div>
      {simpleChoices && <p className="observation-note">{dataset.board==='pb'
        ? '等权就是每家公司算一份。沪深按交易日记录，全A以月末为主，另保留最新观察。'
        : `全A总市值 ÷ 上年全年GDP，范围含沪深北。0.8倍表示市值相当于GDP的80%。本序列从 ${dataset.coverage.start} 起有记录。`}</p>}
      {dataset.id==='valuation_marketcap_gdp_latest' && last && typeof last.marketcap_trillion==='number' && typeof last.gdp_trillion==='number' && typeof primary==='number' && <p className="observation-valuation-formula">
        全A总市值 <b>{observationNumber(last.marketcap_trillion,'万亿元')} 万亿元</b> ÷ {last.gdp_year}年GDP <b>{observationNumber(last.gdp_trillion,'万亿元')} 万亿元</b> = <b>{new Intl.NumberFormat('zh-CN',{maximumFractionDigits:2}).format(primary*100)}%</b>
      </p>}
      {eventRules && series.data?.rows.length ? <p className="observation-note">
        {!last ? '所选日期暂无合成线。计算需要连续 252 个交易日的有效输入。' :
          last.date !== series.data.rows.at(-1)?.date ? `合成线截至 ${last.date}。后续日期的输入或预热尚未齐全。` : null}
      </p> : null}
      {dataset.board === 'etf_flow' && series.data && !last && <p className="observation-note">所选日期暂无可计算的净申赎额，等待 WT 补齐已核单位的价格及相邻交易日总份额。</p>}
      {d?.id==='t2108.ashare' && <T2108Coverage row={last} definitionVersion={d.definition_version} mixedMethods={new Set(series.data?.rows.map(row=>row.method_version || d.definition_version || 'unregistered')).size>1} />}
      <FieldCoverage metric={dataset.id} row={series.data?.rows.at(-1)} />
      {dataset.board==='breaknet' && <div className="observation-breaknet-scope">
        <span className="observation-breaknet-label">观察板块</span>
        <div className="observation-breaknet-segments" role="group" aria-label="板块范围">
          {[['main','主板'],['chinext','创业板'],['star','科创板']].map(([id,label])=><button type="button" key={id}
            aria-pressed={segments.includes(id)} disabled={multipleSegments && segments.length===1 && segments.includes(id)}
            onClick={()=>selectSegments(!multipleSegments?[id]:segments.includes(id)?segments.filter(value=>value!==id):[...segments,id])}>{label}</button>)}
        </div>
        <span className="observation-breaknet-hint">{multipleSegments?'所选板块合并统计':'点击板块直接切换'}</span>
        <button type="button" role="switch" aria-label="多选" aria-checked={multipleSegments} className="observation-breaknet-mode"
          onClick={()=>selectSegments(multipleSegments?[segments[0]]:segments,!multipleSegments)}><span aria-hidden="true" />多选</button>
      </div>}
      {d?.parameters && <div className="observation-inline"><label>窗口<input aria-label="计算窗口" type="number" min="2" max="2000" value={parameters.window} onChange={e => parameter('window', e.target.value)} /></label><label>倍数<input aria-label="通道倍数" type="number" min="0" max="10" step="0.5" value={parameters.k} onChange={e => parameter('k', e.target.value)} /></label><select aria-label="通道算法" value={parameters.method} onChange={e => parameter('method', e.target.value)}><option value="sma">算术均值</option><option value="ema">EMA中心</option><option value="ema_moments">EMA矩通道</option></select>{dataset.board === 'pcr' && <select aria-label="PCR口径" value={parameters.pcr_type} onChange={e => parameter('pcr_type', e.target.value)}><option value="oi">持仓</option><option value="volume">成交</option></select>}</div>}
      {!simpleChoices && !groupedBoard(dataset.board) && <div className="observation-inline">{(dataset.board==='pcr' ? [['both','三图联动'],['upper','只看PCR'],['lower','放大认购/认沽']] : [['both', '上下图'], ['upper', '只看上图'], ['lower', '放大下图']]).map(([id, label]) => <button key={id} className={focus === id ? 'active' : ''} onClick={() => parameter('focus',id)}>{label}</button>)}
        {dataset.board === 'crossmarket' && <><select aria-label="价格比较模式" value={mode} onChange={e => parameter('mode',e.target.value)}><option value="fixed_base">固定基准100</option><option value="window_return">区间涨幅</option><option value="raw_panels">原始点位分图</option></select><select aria-label="成交市场" value={activity} onChange={e => parameter('activity',e.target.value)}><option value="all">两个市场成交</option><option value="a_activity">只看上证成交</option><option value="hscei_activity">只看国企成交</option></select></>}
        {dataset.board === 'cffex' && dataset.id.startsWith('cffex_') && <button onClick={() => setFuturesMatrix(!futuresMatrix)}>{futuresMatrix ? '切换单项详细' : '四品种2×2'}</button>}
      </div>}
      <ReadNotice label="指标数据" query={series} /><ReadNotice label="历史导航" query={history} /><ReadNotice label="指标说明" query={definition} />
      {weeklyExecutive ? (series.data ? <><ExecutiveWeeklyChart catalog={catalog} data={series.data} range={range} navigationCoverage={dateDomain} onRange={updateRange} /><ChartHistoryTrack coverage={coverage} range={range} /></> : series.isPending ? <Message>正在读取周度净减持…</Message> : null) : groupedBoard(dataset.board) ? <MarketObservationGroup catalog={catalog} metric={dataset.id} board={dataset.board} range={range} parameters={parameters} onRange={updateRange}/> : dataset.board === 'cffex' && dataset.id.startsWith('cffex_') && futuresMatrix ? <div className="observation-matrix">{['if', 'ih', 'ic', 'im'].map(product => <FuturesCard key={product} product={product} catalog={catalog} range={range} onRange={updateRange} />)}</div> : !series.data || !d ? series.isPending ? <Message>正在读取所选窗口…</Message> : null : !series.data.rows.length ? <><Message>所选日期没有已发布观察。休市和未披露日期保持空值。</Message><ChartHistoryTrack coverage={coverage} range={range} /></> : <>
        {<ObservationChart definition={d} rows={series.data.rows} history={history.data} range={range} hidden={hidden} focus={focus} mode={mode} activity={activity} onRange={updateRange} onHidden={keys=>parameter('hidden',keys.join(','))} />}
        {eventRules && <div className="observation-line-toggles" aria-label="事件标记">{eventRules.values.map(event => <span key={event.code}><i style={{ background: event.color }} />{event.label}</span>)}</div>}
        {dataset.board === 'crossmarket' && <p className="observation-note">本窗口国企涨幅 {change(series.data.rows, 'hscei_close')}，上证涨幅 {change(series.data.rows, 'a_close')}。</p>}
        {!simpleChoices && <div className="observation-line-toggles">{shownLines.map(line => <label key={line.key}><input type="checkbox" checked={!hidden.includes(line.key)} onChange={() => parameter('hidden', hidden.includes(line.key) ? hidden.filter(key => key !== line.key).join(',') : [...hidden, line.key].join(','))} /><i style={{ background: line.color }} />{line.name} · {d && displayedUnit(line,d,mode)}</label>)}</div>}
      </>}
      {d && <details className="observation-reading"><summary>怎么看这张图 · 点击展开</summary><p><b>{d.how_to_read?.purpose || d.reading}</b></p>{d.how_to_read?.signals.map((signal, i) => <p key={i}>{signal}</p>)}<p>{d.how_to_read?.example}</p><p>{d.how_to_read?.boundary}</p>{d.lines.map(line => <p key={line.key}><b style={{ color: line.color }}>{line.name}（{line.unit}）</b>：{line.reading}</p>)}</details>}
      {d?.term_notes?.length ? <details className="observation-reading"><summary>名词小备注 · 点击展开</summary><dl>{d.term_notes.map(note => <div key={note.term}><dt>{note.term}</dt><dd>{note.note}</dd></div>)}</dl></details> : null}
    </section>}
    secondary={d && <section className="observation-panel"><div className="observation-tabs">{[['rows', '原始数据'], ['reference', '原图对照']].map(([id, label]) => <button key={id} className={detail === id ? 'active' : ''} onClick={() => setDetail(id)}>{label}</button>)}</div>
      {detail === 'rows' && (!series.data ? series.isPending ? <Message>正在读取所选日期的数据表…</Message> : null : <><div className="observation-inline"><ObservationDownload params={{ metric_id: dataset.id, snapshot_id: catalog.snapshot_id, ...range, ...parameters, format: 'csv' }} filename={`${dataset.label}-${range.start}-${range.end}.csv`}>导出当前CSV</ObservationDownload><ObservationDownload params={{ metric_id: dataset.id, snapshot_id: catalog.snapshot_id, ...range, ...parameters, format: 'json' }} filename={`${dataset.label}-${range.start}-${range.end}.json`}>导出当前JSON</ObservationDownload><span>表格与图表固定同一版本</span></div><DataTable key={dataset.id + range.start + range.end} definition={d} rows={series.data.rows} /></>)}
      {detail === 'reference' && <Reference definition={d} version={catalog.snapshot_id} datasetVersion={dataset.dataset_version} range={range} />}
    </section>} />
  </>
}

function InlineBoard({ primary, secondary }: { primary: ReactNode; secondary: ReactNode }) {
  return <>{primary}<details className="observation-panel"><summary>原始数据与原图</summary>{secondary}</details></>
}

function change(rows: Row[], key: string) { const a = rows.find(r => typeof r[key] === 'number')?.[key]; const b = [...rows].reverse().find(r => typeof r[key] === 'number')?.[key]; return typeof a === 'number' && typeof b === 'number' ? value((b / a - 1) * 100) + '%' : '不可用' }
function DataTable({ definition, rows }: { definition: Definition; rows: Row[] }) {
  const [exact,setExact] = useState(false)
  const [page,setPage] = useState(0); const pages = Math.max(1,Math.ceil(rows.length / 100)); const selected = Math.min(page,pages - 1)
  const fields = ['date', ...Object.keys(definition.field_schema).filter(key => key !== 'date')]
  return <><div className="observation-inline"><button disabled={selected === 0} onClick={() => setPage(selected - 1)}>上一页</button><span>第{selected + 1}/{pages}页 · 共{rows.length}条 · 每页100条</span><button disabled={selected + 1 >= pages} onClick={() => setPage(selected + 1)}>下一页</button><label><input type="checkbox" checked={exact} onChange={e=>setExact(e.target.checked)} />显示精确原值</label></div><div className="observation-table-scroll" tabIndex={0}><table><thead><tr>{fields.map(key => <th key={key}>{definition.field_schema[key]?.label || key}{definition.field_schema[key]?.unit ? `（${exact?definition.field_schema[key].unit:observationDisplayUnit(definition.field_schema[key].unit)}）` : ''}</th>)}</tr></thead><tbody>{rows.slice(selected * 100,(selected + 1) * 100).map((row, index) => <tr key={String(row.date) + '-' + index}>{fields.map(key => <td key={key} title={exactObservationValue(row[key],definition.field_schema[key]?.unit)}>{typeof row[key]==='number'?observationNumber(row[key],definition.field_schema[key]?.unit,exact):value(row[key],key)}</td>)}</tr>)}</tbody></table></div></>
}
function FuturesCard({ product, catalog, range, onRange }: { product: string; catalog: Catalog; range: Range; onRange: (r: Range) => void }) {
  const id = 'cffex_' + product
  const version = catalog.snapshot_id
  const futuresVersion = catalog.datasets.find(item => item.id === id)?.dataset_version
  const series = useQuery({ retry: false, queryKey: ['observation', id, version, futuresVersion, range], queryFn: ({ signal }) => getSeries(id, version, range, signal) })
  const history = useQuery({ retry: false, queryKey: ['observation', 'history', id, version, futuresVersion], queryFn: ({ signal }) => getHistory(id, version, signal) })
  const optionsId = { if: 'pcr_io', ih: 'pcr_ho', im: 'pcr_mo', ic: 'pcr_510500' }[product]!
  const optionsVersion = catalog.datasets.find(item => item.id === optionsId)?.dataset_version
  const options = useQuery({ retry: false, queryKey: ['observation', optionsId, version, optionsVersion, range], queryFn: ({ signal }) => getSeries(optionsId, version, range, signal) })
  const optionsHistory = useQuery({ retry: false, queryKey: ['observation', 'history', optionsId, version, optionsVersion], queryFn: ({ signal }) => getHistory(optionsId, version, signal) })
  const definition = series.data && { ...series.data.definition, overlay: true, lines: series.data.definition.lines.filter(line => ['total_oi', 'sse_reference'].includes(line.key)) }
  const counts = options.data && {...options.data.definition, parameters:false, primary_field:'put_oi', reference_levels:[], lines:[
    {key:'put_oi',name:'认沽 Put 持仓',color:'#c65761',panel:'main'},
    {key:'call_oi',name:'认购 Call 持仓',color:'#2768b2',panel:'main'},
    {key:'put_volume',name:'认沽 Put 成交',color:'#d69a23',panel:'context'},
    {key:'call_volume',name:'认购 Call 成交',color:'#24996f',panel:'context'},
  ].map(line=>({...line,unit:'张',shown:true,formula:'官方同产品同方向合约汇总',reading:'数量包含买卖双方，买入方向未知'}))}
  return <article className="observation-futures"><h3>{definition?.label ?? product.toUpperCase()}</h3>
    <ReadNotice label={`${product.toUpperCase()}期货`} query={series} /><ReadNotice label={`${product.toUpperCase()}期货历史导航`} query={history} />
    {definition && series.data ? series.data.rows.length ? <ObservationChart definition={definition} rows={series.data.rows} history={history.data} range={range} hidden={[]} focus="upper" mode="fixed_base" activity="all" onRange={onRange} /> : <p>所选日期没有期货观察数据。</p> : series.isPending ? <p>正在读取期货数据…</p> : null}
    <div className="observation-option-counts"><b>{product === 'ic' ? '中证500ETF期权参照' : '对应指数期权'} · 认沽 Put / 认购 Call</b><p>上图期权持仓，下图当日成交，各自区分Put与Call；数量包含买卖双方，买入方向未知。</p>
      <ReadNotice label={`${product.toUpperCase()}期权`} query={options} /><ReadNotice label={`${product.toUpperCase()}期权历史导航`} query={optionsHistory} />
      {counts && options.data ? options.data.rows.length ? <ObservationChart definition={counts} rows={options.data.rows} history={optionsHistory.data} range={range} hidden={[]} focus="both" mode="fixed_base" activity="all" onRange={onRange} /> : <p>所选日期没有期权观察数据。</p> : options.isPending ? <p>正在读取期权数量…</p> : null}
    </div></article>
}

function Reference({ definition, version, datasetVersion, range }: { definition: Definition; version: string; datasetVersion: string; range: Range }) {
  type Profile = {start?:string;end?:string;crop?:number[];image_size?:number[];date_basis?:string;gaps?:string[];verdict?:string}
  const [original,setOriginal] = useState(true); const [zoom,setZoom] = useState<Range>()
  const query = useQuery({ retry: false, queryKey: ['observation', 'reference', definition.id, version], queryFn: ({ signal }) => read<{ image?: string; profile?:Profile; review?: { status?: string; summary?: string; limitations?: string[] } }>('reference/' + definition.id, { snapshot_id: version }, signal) })
  const profile = query.data?.profile
  const selected = zoom || (original && profile?.start && profile.end ? {start:profile.start,end:profile.end} : range)
  const series = useQuery({ retry: false, queryKey: ['observation','reference-series',definition.id,version,datasetVersion,selected],queryFn:({signal}) => getSeries(definition.id,version,selected,signal) })
  const history = useQuery({ retry: false, queryKey:['observation','history',definition.id,version,datasetVersion],queryFn:({signal})=>getHistory(definition.id,version,signal) })
  const current = series.data?.definition || definition
  const rows = series.data?.rows || []
  const crop = profile?.crop; const size = profile?.image_size
  return <><ReadNotice label="原图资料" query={query} /><ReadNotice label="对照数据" query={series} /><ReadNotice label="对照历史导航" query={history} />
    <div className="observation-inline"><button className={original?'active':''} onClick={()=>{setOriginal(true);setZoom(undefined)}}>原图时间段</button><button className={!original?'active':''} onClick={()=>{setOriginal(false);setZoom(undefined)}}>当前筛选时间段</button><ObservationDownload params={{metric_id:definition.id,snapshot_id:version,...selected,format:'json'}} filename={`${definition.label}-${selected.start}-${selected.end}.json`}>导出本次对照JSON</ObservationDownload></div><p className="observation-note">对照日期 {selected.start} — {selected.end}</p><div className="observation-reference"><div><h3>原图 · 有效图区局部</h3>{query.data?.image ? <>{crop && size ? <svg role="img" aria-label="原图有效图区局部" viewBox={`${crop[0]} ${crop[1]} ${crop[2]-crop[0]} ${crop[3]-crop[1]}`}><image href={query.data.image} width={size[0]} height={size[1]} /></svg> : <img src={query.data.image} alt="用户提供的原始图表" />}<details><summary>展开完整原附件</summary><img src={query.data.image} alt="完整原图附件" /></details></> : <p>{query.isPending ? '正在读取原图…' : query.isError ? '原图暂时无法读取。' : '当前指标尚无原图。'}</p>}</div><div><h3>真实数据对照 · {current.label}</h3>{rows.length ? <ObservationChart definition={current} rows={rows} history={history.data} range={selected} hidden={current.lines.filter(line=>line.shown===false).map(line=>line.key)} focus="both" mode="fixed_base" activity="all" onRange={setZoom} /> : <p>{series.isPending ? '正在读取对照数据…' : series.data ? '所选日期暂无观察数据；保留原始覆盖范围。' : '对照数据暂时无法读取。'}</p>}</div></div></>
}
const ANT_BACKUPS = [
  { key: 'ant_bse_pb_enabled', sourceId: 'ant.bse.pb', label: '北交所历史 PB 备用源' },
  { key: 'ant_indices_enabled', sourceId: 'ant.indices', label: '中港核心与结构指数备用源' },
  { key: 'ant_macro_enabled', sourceId: 'ant.macro', label: '宏观、利率与资金备用源' },
] as const

function Quality({ catalog, schedule }: { catalog: Catalog; schedule?:{timezone:string;times:string[]}|null }) {
  const query = useQuery({ retry: false, queryKey: ['observation', 'updates'], queryFn: ({ signal }) => read<UpdateStatus>('updates', {}, signal), refetchInterval: 60000 })
  const visibleRuns=query.data?.runs?.filter(run=>run.execution_mode!=='source_capture'||run.operation==='ashare_capture'&&run.status!=='attempted')
  return <section className="observation-panel"><h2>更新与数据缺口</h2><p>{schedule ? `每日更新时刻 ${schedule.times.join(' / ')} · ${schedule.timezone==='Asia/Shanghai'?'北京时间':schedule.timezone}` : '更新时刻配置暂不可用'}；实际启用状态见页首。检查时间、源返回的观察末期和已加载末期分别记录。</p>
    <ReadNotice label="更新回执" query={query} />
    {ANT_BACKUPS.map(({ key, sourceId, label }) => {
      const enabled = query.data?.scheduler?.[key]
      if (enabled === undefined) return null
      const run = visibleRuns?.find(item => item.sources?.some(source => source.source_id === sourceId))
      const source = run?.sources?.find(item => item.source_id === sourceId)
      const saved = run?.status === 'success' || run?.status === 'partial'
      return <p key={sourceId}>蚂蚁金融数据 · {label} · {enabled ? '已启用' : '未启用'}
        {enabled && query.data?.scheduler?.state !== 'running' && ' · 调度未在运行'}
        {enabled && (source ? ` · 最近取数：${statusLabel(source.status)}${saved
          ? source.loaded_period ? `，归档至 ${source.loaded_period}` : ''
          : '，目录未确认采用'}` : ' · 等待首次取数')}</p>
    })}
    {query.isPending ? <Message>正在读取更新回执…</Message> : query.data && !query.data.runs?.length && <Message>尚无自动任务回执，当前展示已接纳的历史版本。</Message>}
    {visibleRuns?.filter((run,index,all)=>all.findIndex(item=>item.completed_at===run.completed_at)===index).slice(0,8).map((run,i)=><details key={i} open={i===0}><summary>{new Date(run.completed_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})} · {run.execution_mode==='source_capture'?'日终原件归档':run.execution_mode==='manual'?'手动来源核验':run.execution_mode==='scheduled'?'自动到期窗口':'历史回执'} · {run.execution_mode==='source_capture'?(run.status==='success'?'原件已保存，等待计划发布':'原件待补，继续提供原版本'):statusLabel(run.status)}</summary>{run.execution_mode==='source_capture'?<p>观察日 {run.date}。{run.status==='success'?'本次保存来源原件；页面数据沿每日更新窗口发布。':failureLabel(run.error_code)}</p>:<div className="observation-table-scroll" tabIndex={0}><table><thead><tr><th>来源</th><th>本次结果</th><th>本次取得末期</th><th>已加载末期</th><th>原因与处理</th></tr></thead><tbody>{run.sources?.map(source=><tr key={source.source_id}><td>{sourceLabel(source.source_id)}</td><td>{statusLabel(source.status)}</td><td>{source.status==='checked_disclosure'?'本次仅检查目录':source.latest_period || '本次未取得观察'}</td><td>{source.loaded_period || '见下方口径覆盖'}</td><td>{failureLabel(source.error_code)}</td></tr>)}</tbody></table></div>}</details>)}
    <h3>全部来源覆盖</h3><div className="observation-table-scroll" tabIndex={0}><table><thead><tr><th>口径</th><th>真实频率</th><th>已加载末期</th><th>观察条数</th></tr></thead><tbody>{catalog.datasets.map(d=><tr key={d.id}><td>{d.label}</td><td>{frequencyLabel(d.frequency)}</td><td>{d.coverage.end}</td><td>{d.coverage.observations}</td></tr>)}</tbody></table></div></section>
}
