import { useRef, useState, type ReactNode } from 'react'
import { change, download, read, roles, services, type Action, type Receipt, type Role, type Service, type Settings } from './api'
import { State } from './State'
import { ArchiveProgress } from '../ArchiveProgress'
import { useArchiveStatus } from '../useArchiveStatus'
import { absoluteChinaTime } from '../../components/RelativeTime'

type Props = { act: Action; disabled: boolean }
type Editable = Props & { reload: () => Promise<unknown> }
type FormProps = Editable & { settings: Settings; page: string; control: (service: Service) => ReactNode }

function json(value: FormDataEntryValue | null) {
  try { return JSON.parse(String(value)) }
  catch { throw new Error('JSON 格式有误，请检查引号、逗号和括号。') }
}

export function ConfigForms({ page, settings, act, disabled, reload, control }: FormProps) {
  const { config, version } = settings
  const { observation, collection } = config
  const restartNotice = '请从观衡启动器重启 Guanheng Server 以加载 Web 设置。'
  function form(id: Service | 'settings', title: string, children: ReactNode, action?: ReactNode) {
    return <section className="surface-card" hidden={page !== id}>
      <div className="mgmt-heading"><h2>{title}</h2><div className="mgmt-actions">
        {action}{id !== 'settings' && control(id)}
      </div></div>
      <form className="mgmt-form" onSubmit={event => {
        event.preventDefault()
        const data = new FormData(event.currentTarget)
        const text = (key: string) => String(data.get(key) ?? '').trim()
        void act(async () => {
          const next = structuredClone(config)
          if (id === 'settings') next.autostart_services = data.getAll('auto') as Service[]
          if (id === 'observation') Object.assign(next.observation, {
            max_workers: Number(text('workers')), request_timeout_sec: Number(text('timeout')),
            overlap_days: Number(text('days')), tasks: json(data.get('tasks')),
          })
          if (id === 'collection') {
            next.collection_enabled = data.has('enabled')
            next.storage_root = text('root')
            next.collection = { ...collection, archive_time: text('archive_time'),
              archive_tick: data.has('tick'), contracts: text('contracts') }
          }
          if (id === 'wt_monitor') {
            next.wt_monitor_port = Number(text('port'))
            next.allow_group_control = data.has('allow_group_control')
            next.strategy_root = text('root')
            next.backtest_archive_root = text('backtests')
            next.strategies = json(data.get('strategies'))
          }
          const result = await change<{ web_restart_required?: boolean }>('config', { version, config: next })
          await reload()
          if (result.web_restart_required) return '设置已保存。' + restartNotice
          return '设置已保存。运行中的服务在下次启动时使用新配置。'
        })
      }}>
        {children}
        <div><button className="mgmt-primary" disabled={disabled}>保存设置</button></div>
      </form>
    </section>
  }
  return <>
    {settings.web_restart_required && <p className="mgmt-note" role="status">{restartNotice}</p>}
    {form('observation', '观察任务', <>
      <div className="mgmt-fields">
        <label>并行任务数<input type="number" required min={1} name="workers" defaultValue={observation.max_workers} /></label>
        <label>单次请求超时（秒）<input type="number" required min={1} name="timeout" defaultValue={observation.request_timeout_sec} /></label>
        <label>历史重查天数<input type="number" required min={1} name="days" defaultValue={observation.overlap_days} /></label>
      </div>
      <details><summary>按任务调整启用状态、间隔与超时</summary>
        <label>任务设置（留空对象沿用默认值）<textarea name="tasks" rows={6} defaultValue={JSON.stringify(observation.tasks, null, 2)} /></label>
      </details>
    </>, <button disabled={disabled} onClick={() => act(async () => {
      await change('observations/catalog')
      return '证券目录已刷新。'
    })}>刷新证券目录</button>)}
    {form('collection', '行情采集', <>
      <label className="mgmt-check"><input type="checkbox" name="enabled" defaultChecked={config.collection_enabled} />托管 QuoteFactory</label>
      <label>行情存储根目录<input name="root" defaultValue={config.storage_root} /></label>
      <div className="mgmt-fields">
        <label>QMT 正式归档时间<input required type="time" min="15:30" name="archive_time" defaultValue={collection.archive_time} /></label>
        <label className="mgmt-check"><input type="checkbox" name="tick" defaultChecked={collection.archive_tick} />归档 Tick</label>
      </div>
      <label>自选采集清单<input name="contracts" placeholder="留空使用默认范围" defaultValue={collection.contracts} /></label>
    </>)}
    {form('wt_monitor', 'WT 策略服务', <>
      <label>WtMonSvr 端口<input required type="number" min={1} max={65535} name="port" defaultValue={config.wt_monitor_port} /></label>
      <div>
        <label className="mgmt-check"><input type="checkbox" role="switch" name="allow_group_control"
          defaultChecked={config.allow_group_control} />允许观衡启停在线策略组</label>
        <p className="mgmt-note">保存并重启 Guanheng Server 后生效。关闭后只能查看策略状态，已运行的策略不会自动停止。此设置不改变 QMT Proxy 的交易写入权限。</p>
      </div>
      <label>策略部署目录<input name="root" defaultValue={config.strategy_root} /></label>
      <label>回测结果目录<input name="backtests" defaultValue={config.backtest_archive_root} /></label>
      <label>受管策略组登记<textarea name="strategies" rows={8} defaultValue={JSON.stringify(config.strategies, null, 2)} /></label>
    </>)}
    {form('settings', '随服务端启动', <>
      <div className="mgmt-actions">{(Object.keys(services) as Service[]).map(id =>
        <label key={id} className="mgmt-check"><input type="checkbox" name="auto" value={id}
          defaultChecked={config.autostart_services.includes(id)} />{services[id]}</label>)}</div>
      <p className="mgmt-note">这里只设置基础服务。服务端口和 Windows 登录自启在观衡启动器中设置。</p>
    </>)}
    {page === 'settings' && <section className="surface-card">
      <div className="mgmt-heading"><h2>配置导入与导出</h2></div>
      <div className="mgmt-actions">
        <button disabled={disabled} onClick={() => act(() => download('config/export'))}>导出配置</button>
        <label>导入配置 <input disabled={disabled} type="file" accept="application/json,.json" onChange={event => {
          const file = event.target.files?.[0]
          event.target.value = ''
          if (!file) return
          void act(async () => {
            const bundle = json(await file.text())
            const result = await change<{ web_restart_required?: boolean }>('config/import', { bundle, version })
            await reload()
            if (result.web_restart_required) return '配置已导入。' + restartNotice
            return '配置已导入。请按需重启对应服务。'
          })
        }} /></label>
      </div>
    </section>}
  </>
}

export function Connections({ act, disabled, reload }: Editable) {
  const [role, setRole] = useState<Role>('business')
  const [csr, setCsr] = useState('')
  const form = useRef<HTMLFormElement>(null)
  const path = 'connections/' + role + '/'
  function request(rotate: boolean) {
    if (rotate && !window.confirm('替换未激活的签名请求，继续创建轮换材料？')) return
    void act(async () => {
      const result = await change<{ csr: string }>(path + 'csr', { rotate })
      setCsr(result.csr)
      return '请将签名请求交给 QMT Proxy 管理器签发。'
    })
  }
  function activate(local: boolean) {
    const data = new FormData(form.current!)
    const text = (key: string) => String(data.get(key) ?? '').trim()
    const server = text('host')
    const rawPort = text('port')
    const port = Number(rawPort)
    const override = Boolean(server || rawPort)
    const ca_sha256 = text('fingerprint')
    void act(async () => {
      if ((!local || override) && (!server || !/^\d+$/.test(rawPort) || port < 1 || port > 65535)) {
        throw new Error('请填写 Proxy 实际访问名称和有效端口（1–65535）。')
      }
      if (local) await change(path + 'local', { directory: text('directory'), ca_sha256, ...(override ? { server, port } : {}) })
      else await change(path + 'activate', { ca_sha256, server, port, certificate: text('certificate'), ca: text('ca') })
      await reload()
      return '连接已激活。请按用途重启对应服务。'
    })
  }
  return <section className="surface-card">
    <div className="mgmt-heading"><h2>上游网关连接</h2><button disabled={disabled} onClick={() => act(async () => {
      await change('upstreams/probe')
      return '已探测连接，可在运行总览查看结果。'
    })}>探测连接</button></div>
    <label className="mgmt-actions">连接用途<select value={role} disabled={disabled} onChange={event => {
      setRole(event.target.value as Role)
      setCsr('')
    }}>{Object.entries(roles).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
    <form key={role} ref={form} className="mgmt-form" onSubmit={event => event.preventDefault()}>
      <div className="mgmt-fields">
        <label>Proxy 实际访问名称<input name="host" placeholder="localhost" /></label>
        <label>Proxy 端口<input name="port" type="number" min={1} max={65535} /></label>
      </div>
      <label>已独立核验的 CA SHA-256<input name="fingerprint" minLength={64} maxLength={64} /></label>
      <label>同机四文件凭据目录<input name="directory" /></label>
      <div><button type="button" disabled={disabled} onClick={() => activate(true)}>接入本机凭据</button></div>
      <details>
        <summary>跨机接入与证书轮换</summary>
        <div className="mgmt-actions">
          <button type="button" disabled={disabled} onClick={() => request(false)}>生成或查看 CSR</button>
          <button type="button" disabled={disabled} onClick={() => request(true)}>创建轮换 CSR</button>
        </div>
        {csr && <label>客户端签名请求<textarea rows={6} readOnly value={csr} /></label>}
        <div className="mgmt-fields">
          <label>签发的客户端证书<textarea name="certificate" rows={5} /></label>
          <label>CA 公钥证书<textarea name="ca" rows={5} /></label>
        </div>
        <button type="button" className="mgmt-primary" disabled={disabled} onClick={() => activate(false)}>核验并激活</button>
      </details>
    </form>
  </section>
}

export function Receipts({ act, disabled }: Props) {
  const archive = useArchiveStatus(true, true)
  const progress = archive.isError ? null : archive.data?.progress
  const [rows, setRows] = useState<Receipt[]>()
  const [day, setDay] = useState('')
  return <section className="surface-card">
    <div className="mgmt-heading"><h2>归档回执</h2><div className="mgmt-actions">
      <button disabled={disabled} onClick={() => act(async () => {
        const [result] = await Promise.all([read<{ receipts: Receipt[] }>('collection/receipts'), archive.refetch()])
        setRows(result.receipts)
      })}>刷新回执</button>
      <input aria-label="补数交易日" inputMode="numeric" placeholder="YYYYMMDD" maxLength={8} value={day}
        onChange={event => setDay(event.target.value)} />
      <button disabled={disabled || !/^\d{8}$/.test(day)} onClick={() => act(async () => {
        await change('collection/retry', { day: Number(day) })
        return '已登记补数重试。'
      })}>补数重试</button>
    </div></div>
    {progress && <>
      {progress.in_progress && <State state="pending">{progress.retry ? '正在复核' : '正在归档'}</State>}
      <ArchiveProgress progress={progress} />
    </>}
    {archive.isError && <p className="mgmt-note">暂时无法读取归档进度。</p>}
    {!rows?.length ? <p className="mgmt-note">{rows ? '暂无归档回执。' : '点击「刷新回执」查看最近的归档。'}</p> :
      <div className="account-table-scroll"><table aria-label="归档回执"><thead><tr><th>交易日</th><th>状态</th><th>完成项</th><th>自动重试</th><th>最近更新</th><th>归档明细</th></tr></thead>
        <tbody>{rows.map(row => {
          const failures = Object.entries(row.failures ?? {})
          const retryAt = row.next_auto_retry_at_ms ? new Date(row.next_auto_retry_at_ms).toISOString() : null
          const counted = row.auto_retry_count != null && row.auto_retry_limit != null
          const exhausted = counted && row.auto_retry_count === row.auto_retry_limit && failures.length > 0
          return <tr key={row.day}>
            <td>{row.day}</td><td>{row.retry && '已发布 · '}<State state={row.state}>
              {row.in_progress ? (row.retry ? '正在复核' : '正在归档') : row.interrupted ? '归档中断' : row.retry && failures.length ? '复核待补' : undefined}
            </State></td>
            <td>{row.total_count != null && row.completed_count != null ? `${row.completed_count.toLocaleString('zh-CN')} / ${row.total_count.toLocaleString('zh-CN')}` : '—'}
              {!!row.suspended_count && <div>停牌 {row.suspended_count.toLocaleString('zh-CN')} 项</div>}
              {!!row.no_data_count && <div>无数据 {row.no_data_count.toLocaleString('zh-CN')} 项</div>}</td>
            <td>{counted ? `${row.auto_retry_count} / ${row.auto_retry_limit}` : '—'}
              {!row.in_progress && (exhausted ? <div>已达上限，可手工补数</div>
                : retryAt && <div>下次最早 <time dateTime={retryAt}>{absoluteChinaTime(retryAt)}</time></div>)}</td>
            <td>{row.updated_at ? <time dateTime={row.updated_at}>{absoluteChinaTime(row.updated_at)}</time> : '—'}</td>
            <td>{!failures.length && !row.retained_on_empty_count && '—'}
            {!!failures.length && <details className="archive-receipt-failures">
              <summary>{failures.length.toLocaleString('zh-CN')} 项待补</summary>
              <p>{failures.map(([key, value]) => `${key} ${value === 'source_incomplete' ? 'QMT 数据不完整' : value}`).join('、')}</p>
            </details>}
            {!!row.retained_on_empty_count && <details className="archive-receipt-failures">
              <summary>QMT 返回空，保留旧数据 {row.retained_on_empty_count.toLocaleString('zh-CN')} 项</summary>
              <p>{row.retained_on_empty?.join('、')}</p>
              {row.retained_on_empty_count > (row.retained_on_empty?.length ?? 0) && <p>完整明细见归档回执文件。</p>}
            </details>}</td>
          </tr>
        })}</tbody></table></div>}
  </section>
}

export function Logs({ act, disabled, initialUnit }: Props & { initialUnit?: string | null }) {
  const [unit, setUnit] = useState(initialUnit && Object.hasOwn(services, initialUnit) ? initialUnit : 'web')
  const [log, setLog] = useState('')
  return <section className="surface-card">
    <div className="mgmt-heading"><h2>服务日志</h2><div className="mgmt-actions">
      <select aria-label="日志服务" disabled={disabled} value={unit} onChange={event => { setUnit(event.target.value); setLog('') }}>
        <option value="web">Guanheng Server</option>
        {Object.entries(services).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select>
      <button disabled={disabled} onClick={() => act(async () => { setLog((await read<{ log: string }>('logs/' + unit)).log || '暂无日志') })}>刷新日志</button>
      <button disabled={disabled} onClick={() => act(() => download('diagnostics'))}>下载诊断包</button>
    </div></div>
    <pre tabIndex={0}>{log || '点击「刷新日志」查看所选服务的近期日志。'}</pre>
  </section>
}
