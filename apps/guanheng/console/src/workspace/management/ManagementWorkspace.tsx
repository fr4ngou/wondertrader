import { ArchiveRange } from './ArchiveRange'
import { useContext, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { RefreshCw, ShieldAlert } from 'lucide-react'
import { absoluteChinaTime } from '../../components/RelativeTime'
import { SessionControlsContext, type SessionControls } from '../../sessionControls'
import { change, message, read, roles, services, SessionRequired, type Activity, type Service, type Settings, type Status } from './api'
import { ConfigForms, Connections, Logs, Receipts } from './ManagementForms'
import { State } from './State'
import './management.css'

const pages = {
  overview: '运行总览', gateways: '上游网关连接', observation: '市场观察', collection: '行情采集',
  wt_monitor: 'WT 策略服务', logs: '日志与诊断', settings: '系统设置',
}
type Page = keyof typeof pages

function LoginSecurity({ username, busy, error, change: changeSession }: SessionControls) {
  return <section className="mgmt-security" aria-label="登录与安全">
    <section className="surface-card">
      <div className="mgmt-heading"><h2>修改密码</h2><small>当前用户 {username}</small></div>
      <form className="mgmt-form mgmt-security-form" onSubmit={event => {
        event.preventDefault()
        void changeSession('password', new FormData(event.currentTarget))
      }}>
        <div className="mgmt-fields">
          <label>当前密码<input type="password" name="current_password" autoComplete="current-password" required maxLength={256} /></label>
          <label>新密码<input type="password" name="new_password" autoComplete="new-password" required minLength={15} maxLength={256} /></label>
        </div>
        <div className="mgmt-actions"><button type="submit" className="mgmt-primary" disabled={busy}>修改密码并退出全部设备</button></div>
      </form>
    </section>
    <section className="surface-card">
      <div className="mgmt-heading"><h2>登录会话</h2></div>
      <div className="mgmt-actions">
        <button type="button" disabled={busy} onClick={() => void changeSession('logout')}>退出当前设备</button>
        <button type="button" disabled={busy} onClick={() => void changeSession('logout-all')}>退出全部设备</button>
      </div>
    </section>
    {error && <div className="mgmt-banner" role="alert">{error}</div>}
  </section>
}

function activitySummary(result: Activity) {
  const a = result.activity
  const warnings = [
    a?.web_unknown && 'Web 活动待核实，请检查观衡服务端',
    a?.wt_unknown && '策略运行状态未知，请检查 WtMonSvr 服务及登录配置',
    (a?.wt_running || a?.active_strategies?.length) && '请先在策略页停止在线策略',
    a?.backtest_tasks?.length && '请等待回测完成，或取消回测并核实退出状态',
    a?.archiving && '请等待当前归档完成',
    (a?.pending_operations?.length || a?.complete === false) && '任务清单还有待核实项',
    result.state === 'stop_timeout' && '等待停止超时，请核对' + result.remaining?.map(name => services[name]).join('、'),
  ].filter(Boolean)
  const text: Record<string, string> = {
    prepared: '已核对活动，可以停止基础服务。观衡 Web 将继续运行。', waiting: '等待活动结束后重新核对。',
    resuming: '正在恢复任务准入。', stopping: '正在停止服务。', resumed: '已恢复接受新任务。', completed: '基础服务已停止。',
  }
  return warnings.join('。') || text[result.state] || '请重新核对服务状态。'
}

function StopDialog({ service, busy, close, proceed, result, error }: {
  service: Service | 'all'; busy: boolean; close: () => void; result?: Activity; error?: string
  proceed: (action: 'prepare' | 'continue' | 'cancel') => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  const all = service === 'all'
  const detail = service === 'collection' ? '盘中全推采集、正式归档和手工补数将停止调度。' : '其他服务将继续运行。'
  return <dialog className="mgmt-dialog" aria-labelledby="mgmt-stop-title" ref={ref}
    onCancel={event => { event.preventDefault(); if (!busy) close() }}>
    <h2 id="mgmt-stop-title">停止{all ? '基础服务' : services[service]}</h2>
    <p role="status">{error || (all ? result ? activitySummary(result) : '正在核对活动，请稍候…' : detail)}</p>
    {all && <p className="mgmt-note">关闭提示后仍暂停新任务。若要取消停机，请选择「恢复任务准入」。</p>}
    <div className="mgmt-actions">
      {all && <>
        <button disabled={busy} onClick={() => proceed('prepare')}>重新核对</button>
        <button disabled={busy} onClick={() => proceed('cancel')}>恢复任务准入</button>
      </>}
      <button disabled={busy} onClick={close}>{all ? '关闭提示' : '取消'}</button>
      <button className="mgmt-danger" disabled={busy || (all && !['prepared', 'stop_timeout'].includes(result?.state ?? ''))}
        onClick={() => proceed('continue')}>确认停止{all && '基础服务'}</button>
    </div>
  </dialog>
}

export default function ManagementWorkspace() {
  const [params] = useSearchParams()
  const session = useContext(SessionControlsContext)
  const tab = params.get('tab') ?? ''
  const page = (Object.hasOwn(pages, tab) ? tab : 'overview') as Page
  const localManagement = session?.managementAvailable !== false
  const security = session && (!localManagement || tab === 'security')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ text: string; error?: boolean }>()
  const [stopping, setStopping] = useState<Service | 'all'>()
  const [review, setReview] = useState<Activity>()
  const status = useQuery({
    queryKey: ['management-status'], queryFn: ({ signal }) => read<Status>('status', signal),
    enabled: !security, retry: false, gcTime: 0,
    refetchInterval: query => query.state.error instanceof SessionRequired ? false : 3000,
  })
  const config = useQuery({
    queryKey: ['management-config'], queryFn: ({ signal }) => read<Settings>('config', signal),
    retry: false, gcTime: 0, enabled: !security && status.isSuccess, staleTime: Infinity,
  })
  const exit = status.data?.exit
  const pending = ['waiting', 'prepared', 'stopping', 'resuming'].includes(exit?.state ?? '')
  useEffect(() => {
    if (status.isError) { setStopping(undefined); setReview(undefined) }
    if (exit?.state === 'resumed' && review?.state === 'resuming') {
      setStopping(undefined)
      setReview(undefined)
      setNotice({ text: '已恢复接受新任务。' })
    }
  }, [status.isError, exit?.state, review?.state])

  async function act(run: () => Promise<string | void>) {
    if (busy) return
    setBusy(true)
    setNotice(undefined)
    try {
      const text = await run()
      if (text) setNotice({ text })
    } catch (error) {
      setNotice({ text: message(error), error: true })
    } finally {
      await status.refetch()
      setBusy(false)
    }
  }

  function service(name: Service | 'all', action: 'start' | 'stop') {
    return act(async () => {
      const result = await change<{ stopped?: boolean; skipped?: Partial<Record<Service, string>> }>(`services/${name}/${action}`)
      if (result.stopped === false) throw new Error('服务退出超时，请检查日志。')
      const skipped = (Object.keys(result.skipped ?? {}) as Service[]).map(id => services[id])
      setStopping(undefined)
      return skipped.length ? '已跳过' + skipped.join('、') + '，请查看表格中的说明。'
        : action === 'stop' && name !== 'all' ? services[name] + '已停止。' : '已提交启动请求。'
    })
  }

  function reviewStop(action: 'prepare' | 'continue' | 'cancel') {
    if (stopping && stopping !== 'all') return service(stopping, 'stop')
    setStopping('all')
    setReview(undefined)
    return act(async () => {
      const result = await change<Activity>('system/exit/' + action, { close: false })
      if (['completed', 'resumed'].includes(result.state)) {
        setStopping(undefined)
        return activitySummary(result)
      }
      setReview(result)
    })
  }

  const data = status.data
  const disabled = busy || pending
  function confirmStop(name: Service) {
    setNotice(undefined)
    setStopping(name)
  }
  function control(name: Service, showName = false) {
    const unit = data!.services[name]
    if (['disabled', 'unconfigured'].includes(unit.state)) {
      return !showName && <Link to={'?tab=' + name} aria-label={'配置' + services[name]}>去配置</Link>
    }
    const stop = unit.pid || unit.desired
    const label = stop ? (unit.pid ? '停止' : '取消启动') : '启动'
    const recovery = name === 'wt_monitor' && !stop && ['waiting', 'prepared'].includes(exit?.state ?? '')
    return <button disabled={busy || (pending && !recovery) || unit.state === 'stopping'} aria-label={label + services[name]}
      onClick={() => stop ? confirmStop(name) : void service(name, 'start')}>{label}{showName && services[name]}</button>
  }
  function refresh() {
    void status.refetch()
    if (config.isError) void config.refetch()
  }
  return <div className="workspace-page mgmt">
    <div className="page-heading">
      <h1>系统管理</h1>
      {!security && <div className="mgmt-actions">
        {status.isSuccess && <small>更新于 {absoluteChinaTime(new Date(status.dataUpdatedAt).toISOString())}</small>}
        <button disabled={busy || status.isFetching} onClick={refresh}><RefreshCw size={14} />刷新</button>
      </div>}
    </div>
    {(session || status.isSuccess) && <nav className="mgmt-tabs" aria-label="管理分组">
      {localManagement && Object.entries(pages).map(([id, label]) => <Link key={id} aria-current={!security && page === id ? 'page' : undefined}
        to={id === 'overview' ? '/management' : '?tab=' + id} onClick={() => setNotice(undefined)}>{label}</Link>)}
      {session && <Link aria-current={security ? 'page' : undefined} to="?tab=security">登录与安全</Link>}
    </nav>}
    {security ? <LoginSecurity {...session} /> : status.isPending ? <p role="status">正在读取服务状态…</p> : status.isError ?
      <section className="surface-card mgmt-unavailable" role="alert"><ShieldAlert size={22} />
        <div><h2>{status.error instanceof SessionRequired ? '需要管理权限' : '系统管理暂不可用'}</h2><p>{message(status.error)}</p></div>
      </section> : <>
      {(pending || exit?.warning) && <div className="mgmt-banner" role="status">
        {exit?.warning || (exit?.state === 'resuming' ? '正在恢复任务准入。' : '已暂停新策略和回测，正在核对停机条件。')}
        {pending && exit?.state !== 'resuming' && <button disabled={busy} onClick={() => reviewStop('prepare')}>查看停机核对</button>}
      </div>}
      {notice && !stopping && <div className="mgmt-banner" role={notice.error ? 'alert' : 'status'}>{notice.text}
        <button onClick={() => setNotice(undefined)}>关闭提示</button></div>}
      {page === 'overview' && <>
        <section className="surface-card">
          <div className="mgmt-heading"><h2>基础服务</h2><div className="mgmt-actions">
            <button className="mgmt-primary" disabled={disabled} onClick={() => service('all', 'start')}>启动基础服务</button>
            <button disabled={disabled} onClick={() => reviewStop('prepare')}>停止基础服务</button>
          </div></div>
          <div className="account-table-scroll"><table className="mgmt-services" aria-label="基础服务">
            <thead><tr><th>服务</th><th>状态</th><th>进程 ID</th><th>说明</th><th>操作</th></tr></thead>
            <tbody>{(Object.keys(services) as Service[]).map(name => {
              const unit = status.data.services[name]
              return <tr key={name}><td>{services[name]}</td>
                <td><State state={unit.state}>{unit.state === 'unconfigured' ? '未配置' : undefined}</State></td>
                <td data-label="进程 ID">{unit.pid || '—'}</td><td className={!unit.reason && !unit.retry_in_seconds ? 'mgmt-empty' : ''}>{unit.reason || '—'}{unit.retry_in_seconds ? `，${unit.retry_in_seconds} 秒后重试` : ''}</td>
                <td>{control(name)}</td></tr>
            })}</tbody>
          </table></div>
          <p className="mgmt-note">停止基础服务后，观衡 Web 仍可访问。</p>
        </section>
        <section className="surface-card">
          <div className="mgmt-heading"><h2>上游连接</h2><button disabled={busy} onClick={() => act(async () => {
            await change('upstreams/probe')
            return '已更新上游状态。'
          })}>探测连接</button></div>
          <div className="account-table-scroll"><table className="mgmt-upstreams" aria-label="上游连接">
            <thead><tr><th>连接用途</th><th>状态</th><th>交易路由</th><th>探测时延</th><th>时钟偏差</th></tr></thead>
            <tbody>{(Object.keys(roles) as Array<keyof typeof roles>).map(name => {
              const unit = status.data.upstreams[name]
              return <tr key={name}><td>{roles[name]}</td><td><State state={unit.state} /></td>
                <td data-label="交易路由">{unit.active_trade_route === 'local_paper' ? '本地仿真' : unit.active_trade_route === 'qmt_counter' ? 'QMT 柜台' : '—'}</td>
                <td data-label="探测时延">{unit.rtt_ms != null ? unit.rtt_ms + ' ms' : unit.reason || '—'}</td>
                <td data-label="时钟偏差">{unit.clock_offset_ms != null ? unit.clock_offset_ms + ' ms' : '—'}</td></tr>
            })}</tbody>
          </table></div>
        </section>
      </>}
      <div hidden={page !== 'gateways'}><Connections act={act} disabled={disabled} reload={config.refetch} /></div>
      {config.isSuccess ? <ConfigForms key={config.data.version} page={page} settings={config.data} act={act} disabled={disabled}
        reload={config.refetch} control={name => control(name, true)} /> :
        config.isError ? <p role="alert">{message(config.error)} <button onClick={refresh}>重新读取设置</button></p> :
          <p role="status">正在读取设置…</p>}
      {page === 'collection' && <><Receipts act={act} disabled={disabled} /><ArchiveRange act={act} disabled={disabled} /></>}
      {page === 'logs' && <Logs key={params.get('service')} initialUnit={params.get('service')} act={act} disabled={busy} />}
      {stopping && <StopDialog service={stopping} busy={busy} close={() => { setStopping(undefined); setNotice(undefined) }}
        result={review} error={notice?.error ? notice.text : undefined} proceed={reviewStop} />}
    </>}
  </div>
}
