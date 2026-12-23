import { useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchBacktestArchiveSummaries } from './backtestApi'
import { fetchWtpyArchive, type NativeReport } from './wtpyArchiveApi'
import { StrategyGroups, useStrategyGroups } from './StrategyGroups'
import { formOptions, keepOperation, request, RunFields, type Choice, type ControlAccess, type DeploymentTarget } from './WtRunControls'

/** 清单输入；运行条件留在目标页面。 */
export type Inputs = {
  /** 标的列表。 */ instruments?: string[]
  /** 对照标的。 */ benchmarks?: string[]
  /** 策略字段。 */ parameters: Record<string, unknown>
}
/** 页面传递或持久化的版本化草稿。 */
export type Draft = Inputs & {
  /** 主策略编号。 */ strategy: string
  /** 精确版本。 */ version: string
  /** 已登记组。 */ group_id?: string
  /** 来源组修订。 */ group_revision?: string
  /** 仅供页面匹配来源身份，不提交为执行参数。 */ identities?: Record<string, string>
  /** 按成员名隔离的输入。 */ overrides?: Record<string, Inputs>
}
/** 可复用的运行快照。 */
export type Snapshot = Inputs & {
  /** 主策略编号。 */ strategy: string
  /** 本次运行版本。 */ strategy_version: string
  /** 对应保存组。 */ portfolio_id?: string
  /** 启动时定义。 */ group_revision?: string
  /** 逐成员有效参数。 */ members?: (Inputs & { /** 实例编号。 */ instance_name: string; /** 成员策略。 */ strategy: string; /** 成员版本。 */ strategy_version: string })[]
}
export function carry(snapshot: Snapshot): Draft {
  const options = ({ parameters, instruments, benchmarks }: Inputs) => ({ parameters, instruments, benchmarks })
  return { ...options(snapshot), strategy: snapshot.strategy, version: snapshot.strategy_version,
    group_id: snapshot.portfolio_id, group_revision: snapshot.group_revision,
    identities: Object.fromEntries((snapshot.members ?? []).map(member =>
      [member.instance_name, member.strategy + '@' + member.strategy_version])),
    overrides: Object.fromEntries((snapshot.members ?? []).map(member => [member.instance_name, options(member)])) }
}
export function reportDraft(report: NativeReport) {
  const meta = report.schema === 'guanheng.wtpy-backtest-view.v2' ? report.provenance : undefined
  return carry(report.portfolio?.snapshot ?? { strategy: report.strategy.id, strategy_version: report.strategy.version,
    parameters: meta?.parameters ?? {}, instruments: meta?.instruments, benchmarks: meta?.benchmarks })
}

async function restoreSource(report: string | null, run: string | null, group: string | null, signal: AbortSignal) {
  if (report) {
    const index = await fetchBacktestArchiveSummaries(signal)
    const entry = index.runs.find(row => row.run_id === report)
    if (entry) return reportDraft(await fetchWtpyArchive(entry, 0, signal))
  } else if (run) {
    const path = 'strategy-control' + (group ? '?group_id=' + encodeURIComponent(group) : '')
    const current = (await request<ControlAccess>(path, 'GET', undefined, signal)).current_run
    if (current?.run_id === run && current.settings && current.strategy_id && current.strategy_version) {
      return carry({ ...current.settings, strategy: current.strategy_id, strategy_version: current.strategy_version })
    }
  }
  throw Error('来源记录已变化，请返回原详情重新选择')
}

/** 在线预览的授权目标和确认凭证。 */
type Preview = DeploymentTarget & {
  /** 绑定组、配置和部署。 */ preview_digest: string
  /** 服务端失效时间，Unix 秒。 */ expires_at?: number
  /** 实际槽位。 */ group_id: string
  /** 首次登记。 */ auto_create?: boolean
  /** 复用自动组。 */ reuse_auto?: boolean
  /** 同策略候选。 */ existing_groups?: { /** 授权槽。 */ group_id: string; /** 组名。 */ name: string }[]
  /** 已发现进程。 */ live_groups?: string[]
  /** 解析后的精确版本。 */ strategy_version: string
  /** 有效设置，版本由预览外层提供。 */ effective: Omit<Snapshot, 'strategy_version'>
  /** 执行条件。 */ conditions: Record<string, boolean>
}
/** 三个入口共享清单和校验；回测与在线各自确认运行条件。 */
type Mode = 'manage' | 'online' | 'backtest'

export default function StrategyLaunch({ mode }: { /** 当前工作区。 */ mode: Mode }) {
  const [params] = useSearchParams()
  const [opened, setOpened] = useState(false)
  const location = useLocation()
  if (mode === 'manage') return <section className="workspace-page"><h1>策略管理</h1><Editor mode={mode} /></section>
  return <details className="surface-card run-summary" open={opened || params.has('launch')}
    onToggle={event => setOpened(event.currentTarget.open)}>
    <summary>{mode === 'online' ? '选择策略或组合启动在线' : '策略草稿与 CTA 组合回测'}</summary>
    {(opened || params.has('launch')) && <Editor key={location.key} mode={mode} />}
  </details>
}

function Editor({ mode }: { /** 目标模式。 */ mode: Mode }) {
  const directory = useStrategyGroups()
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const client = useQueryClient()
  const carried: Draft | undefined = useLocation().state?.draft
  const [tab] = useState(() => crypto.randomUUID())
  const report = params.get('source_report')
  const run = params.get('source_run')
  const sourceGroup = params.get('monitor_group')
  const restore = !carried && !!(report || run)
  const source = useQuery({ queryKey: ['strategy-source', report, run, sourceGroup], enabled: restore, retry: false,
    queryFn: ({ signal }) => restoreSource(report, run, sourceGroup, signal) })
  const incoming = carried ?? (restore ? source.data : undefined)
  const [transferred, setTransferred] = useState<Draft>()
  const testing = mode === 'backtest'
  const control = useQuery({ queryKey: ['strategy-control'], queryFn: ({ signal }) => request<ControlAccess>('strategy-control', 'GET', undefined, signal) })
  const catalogue = useQuery({ queryKey: ['backtest-runners'], queryFn: ({ signal }) => request<Choice[]>('backtest-jobs', 'GET', undefined, signal), enabled: testing })
  const drafts = useQuery({ queryKey: ['strategy-drafts'], queryFn: ({ signal }) => request<Record<string, Draft>>('strategy-control/drafts', 'GET', undefined, signal) })
  const choices = (testing ? catalogue.data : control.data?.strategies) ?? []
  const groups = directory.data?.groups ?? {}
  const [target, setTarget] = useState('')
  const groupId = target ? (target.startsWith('group:') ? target.slice(6) : '') : incoming?.group_id ?? params.get('monitor_group') ?? ''
  const group = groups[groupId]
  const strategy = group?.strategy ?? (target ? target.slice(9) : incoming?.strategy ?? params.get('strategy')?.split('@')[0] ?? choices[0]?.id)
  const key = groupId ? 'group:' + groupId : 'strategy:' + strategy
  const pinned = !target && (incoming?.version || params.get('strategy')?.split('@')[1])
  const item = choices.find(choice => choice.id === strategy && (!pinned || choice.strategy_version === pinned))
  const savedDraft = drafts.data?.[key]
  const draft = transferred || (!target && incoming) || (groupId && savedDraft?.group_revision !== group?.revision ? undefined : savedDraft)
  const primary = useRef<HTMLFormElement>(null)
  const memberForms = useRef(new Map<string, HTMLFormElement>())
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<{ /** 目标。 */ result: Preview; /** 原请求。 */ body: Draft; /** 重试幂等键。 */ id: string }>()
  function choose(next: string) {
    setTransferred(undefined); setTarget(next); setPreview(undefined); setMessage('')
  }
  function switchGroup(id: string) {
    const next = groups[id]
    if (!next || !preview || next.strategy !== preview.body.strategy) {
      setMessage('组合已变化，请刷新目录重新选择'); return
    }
    const values = carry({ ...preview.result.effective, strategy_version: preview.result.strategy_version })
    const overrides: Record<string, Inputs> = Object.create(null)
    const changes: string[] = []
    for (const member of next.members) {
      const identity = (member.strategy || next.strategy) + '@' + (member.version || values.version)
      if (values.identities?.[member.name] === identity && values.overrides?.[member.name]) {
        overrides[member.name] = values.overrides[member.name]
      } else changes.push(member.name + ' 使用目标组配置')
    }
    for (const name of Object.keys(values.overrides ?? {})) {
      if (!overrides[name]) changes.push(name + ' 原覆盖已移除')
    }
    choose('group:' + id)
    setTransferred({ ...values, group_id: id, group_revision: next.revision, overrides })
    setMessage(['已保留同版本主策略参数，请重新预览', ...changes].join('；'))
  }
  const stale = draft && (draft.strategy !== item?.id || draft.version !== item?.strategy_version || (groupId && draft.group_revision !== group?.revision))
  const members = (group?.members ?? []).map(member => ({ member, choice: choices.find(choice => choice.id === (member.strategy || strategy) && (!member.version || member.version === choice.strategy_version)) }))
  const allocations = group && item ? [
    { name: item.id, parameters: draft?.parameters },
    ...members.map(({ member }) => ({ name: member.name, parameters: draft?.overrides?.[member.name]?.parameters ?? member.parameters })),
  ] : []
  async function act(action: Mode | 'confirm') {
    if (busy || !item || stale || !primary.current?.reportValidity()) return
    const overrides: Record<string, Inputs> = Object.create(null)
    for (const { member, choice } of members) {
      const form = memberForms.current.get(member.name)
      if (!form?.reportValidity() || !choice) return
      overrides[member.name] = formOptions(choice, new FormData(form))
    }
    const data = new FormData(primary.current)
    const { slippage, ...options } = formOptions(item, data)
    const body = { ...options, strategy: item.id, version: item.strategy_version!, group_id: groupId || undefined,
      group_revision: group?.revision, overrides }
    setBusy(true); setMessage('')
    try {
      if (action === 'confirm' && preview) {
        const { group_revision, ...input } = preview.body
        const { result } = preview
        await request('strategy-control', 'POST', { ...input, tab_id: tab, action: 'start', operation_id: preview.id,
          expected_execution_mode: result.execution_mode, preview_digest: result.preview_digest })
        keepOperation(result.group_id, preview.id)
        await client.invalidateQueries({ queryKey: ['strategy-control'] })
        navigate('/strategies?' + new URLSearchParams({ strategy: item.id + '@' + body.version, monitor_group: result.group_id }))
        return
      }
      if (mode === 'manage') {
        if (action === 'manage') {
          await request('strategy-control/drafts', 'PUT', body)
          await drafts.refetch(); setMessage('已保存策略参数'); return
        }
        navigate((action === 'online' ? '/strategies?' : '/backtests?') + new URLSearchParams({ strategy: item.id + '@' + body.version, launch: '1', ...(groupId ? { monitor_group: groupId } : {}) }), { state: { draft: body } })
        return
      }
      const resolved = await request<{ /** 模式变化字段。 */ differences: string[]; /** 最终输入。 */ effective: Snapshot }>('strategy-control/resolve?mode=' + mode, 'POST', body)
      if (resolved.differences.length) setMessage('模式差异：' + resolved.differences.join('、'))
      if (testing) {
        const job = crypto.randomUUID()
        const fees = Object.fromEntries(['commission_bps', 'minimum_fee', 'sell_tax_bps'].map(field => [field, Number(data.get(field))]))
        const weights = Object.fromEntries(allocations.map(({ name }) => [name, Number(data.get('weight:' + name))]))
        const { version, ...inputs } = body
        await request('backtest-jobs/' + job, 'PUT', { ...inputs, strategy_version: version, slippage, start: data.get('start'), end: data.get('end'),
          ...(groupId ? { initial_capital: Number(data.get('capital')), fees, ...(data.has('allocate') ? { weights } : {}), data_source: 'wt_local' } : {}) })
        void client.invalidateQueries({ queryKey: ['backtest-tasks'] })
        navigate('/backtests?' + new URLSearchParams({ strategy: item.id + '@' + version, job }))
      } else {
        const { group_revision, ...input } = body
        const result = await request<Preview>('strategy-control/preview', 'POST', { ...input, tab_id: tab, action: 'start', expected_execution_mode: item.deployment_target?.execution_mode })
        if (group_revision && result.effective.group_revision !== group_revision) throw Error('组定义已变化，请重新选择')
        setPreview({ result, body, id: crypto.randomUUID() })
      }
    } catch (error) { setMessage(error instanceof Error ? error.message : '请核对后重试') }
    finally { setBusy(false) }
  }
  if (!target && restore && !incoming) return <p role="status">{source.isError ? '来源记录无法恢复，请返回原详情重新选择。' : '正在恢复来源参数…'}</p>
  const result = preview?.result
  const differences = draft && item ? [...new Set([...Object.keys(draft.parameters), ...Object.keys(item.parameters ?? {})])]
    .filter(field => Object.hasOwn(draft.parameters, field) !== Object.hasOwn(item.parameters ?? {}, field)) : []
  for (const { member, choice } of members) {
    const prior = draft?.overrides?.[member.name]?.parameters
    if (!prior || !choice) continue
    for (const field of new Set([...Object.keys(prior), ...Object.keys(choice.parameters ?? {})])) {
      if (Object.hasOwn(prior, field) !== Object.hasOwn(choice.parameters ?? {}, field)) differences.push(member.name + '.' + field)
    }
  }
  return <>
    {mode === 'manage' && <StrategyGroups directory={directory} selected={groupId} choose={id => choose(id ? 'group:' + id : '')} strategies={choices} enabled={!!control.data?.enabled} />}
    <section className="surface-card run-summary"><div className="run-actions"><label>运行目标<select value={key} disabled={busy} onChange={event => choose(event.target.value)}>
      {choices.map(choice => <option key={choice.id} value={'strategy:' + choice.id}>{choice.name} · {choice.strategy_version}</option>)}
      {Object.entries(groups).map(([id, row]) => <option key={id} value={'group:' + id}>组合 · {row.name} · {id}</option>)}
    </select></label></div>
    {draft && mode !== 'manage' && <p>已带入策略参数，运行条件请重新确认。模式差异：{differences.join('、') || '无'}</p>}
    {stale || (groupId && !group) || (!item && !control.isPending && !catalogue.isFetching) ? <p role="alert">本机缺少对应可执行版本或组合定义已变化，请重新选择。</p> :
      item && !drafts.isPending && <div key={key + group?.revision + JSON.stringify(draft)} onChange={() => setPreview(undefined)}>
        <form ref={primary} className="bt-run-form" onSubmit={event => event.preventDefault()}><RunFields item={item} backtest={testing} draft={draft && { ...draft, values: draft.parameters }} />
          {testing && group && <><strong>正式行情 · 本地 DSB</strong>
            <label><input type="checkbox" name="allocate" defaultChecked={allocations.some(({ parameters }) => !!(parameters?.initial_cash || parameters?.allocation_cash))} />指定成员模拟本金比例（勾选后计算成员收益率）</label>
            {allocations.map(({ name, parameters }) => <label key={name}>{name} · 模拟权重
              <input type="number" min="0.000001" step="any" name={'weight:' + name} required
                defaultValue={Number(parameters?.initial_cash || parameters?.allocation_cash || 1)} /></label>)}
            {Object.entries({ capital: '模拟本金（元）', commission_bps: '佣金（基点）', minimum_fee: '最低佣金（元）', sell_tax_bps: '卖出税（基点）' }).map(([field, label]) => <label key={field}>{label}<input required type="number" name={field} min={field === 'capital' ? 0.01 : 0} step="0.01" defaultValue={field === 'capital' ? undefined : 0} /></label>)}
          </>}
        </form>
        {members.map(({ member, choice }) => {
          const saved = draft?.overrides?.[member.name] ?? member
          return <form className="bt-run-form" key={member.name} ref={form => {
            if (form) memberForms.current.set(member.name, form)
            else memberForms.current.delete(member.name)
          }} onSubmit={event => event.preventDefault()}><strong>{member.name}</strong>
            {choice ? <RunFields item={choice} draft={{ ...saved, values: saved.parameters ?? {} }} /> : '缺少成员版本'}</form>
        })}
        <div className="run-actions">
          {mode === 'manage' && <button disabled={busy || members.some(row => !row.choice)} onClick={() => void act('manage')}>保存草稿</button>}
          {mode !== 'online' && <button disabled={busy || members.some(row => !row.choice)} onClick={() => void act('backtest')}>{testing ? '提交回测任务' : '发起回测'}</button>}
          {!testing && <button disabled={busy || members.some(row => !row.choice)} onClick={() => void act('online')}>{mode === 'manage' ? '启动在线' : '预览在线启动'}</button>}
        </div>
      </div>}
    {result && !stale && <div className="run-confirmation"><h3>{result.auto_create ? '确认时自动建组' : result.reuse_auto ? '复用自动组' : '使用已登记组合'} · {result.group_id}</h3>
      <p><strong role={result.execution_mode === 'qmt_counter' ? 'alert' : undefined}>
        {{ read_only: '仅观察', local_paper: '本地仿真', qmt_counter: 'QMT 柜台 · 允许发送委托' }[result.execution_mode ?? 'read_only']}
      </strong> · {result.effective.strategy} @ {preview?.body.version}</p>
      <dl className="strategy-preview-fields">
        <dt>脱敏账户</dt><dd>{result.binding_id ?? '未绑定账户'}</dd>
        <dt>账户环境</dt><dd>{result.account_environment === 'simulation' ? '本地仿真（配置标记）'
          : result.account_environment === 'live' ? '实盘（配置标记，券商环境未核实）' : '账户环境待核验'}</dd>
        <dt>交易路由</dt><dd>{result.trade_route ?? 'observe_only'}</dd>
        <dt>执行权限</dt><dd>{result.conditions?.writable ? '允许写入' : '只读'} · {result.conditions?.allocation ? '启用分账' : '无分账'}</dd>
        {result.expires_at && <><dt>确认截止</dt><dd>{new Date(result.expires_at * 1000).toLocaleTimeString()}</dd></>}
      </dl>
      {[{ ...result.effective, instance_name: result.effective.strategy }, ...(result.effective.members ?? [])].map(member => {
        const name = member.instance_name
        return <section key={name}><strong>{name} · {member.instruments?.join('、')}</strong>
          <dl className="strategy-preview-fields">{Object.entries(member.parameters).map(([field, value]) =>
            <div key={field}><dt>{choices.find(choice => choice.id === member.strategy)?.parameters?.[field]?.label ?? field}</dt><dd>{String(value)}</dd></div>)}</dl>
        </section>
      })}
      <p>同策略在线组：{result.live_groups?.join('、') || '无'}</p>
      {result.existing_groups?.map(row => <button key={row.group_id} onClick={() => switchGroup(row.group_id)}>改用 {row.name}</button>)}
      <details><summary>技术详情</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify({ ...result.effective, conditions: result.conditions }, null, 2)}</pre></details>
      <button disabled={busy} onClick={() => void act('confirm')}>确认启动在线</button></div>}
    {message && <p role="status">{message}</p>}
    </section>
  </>
}
