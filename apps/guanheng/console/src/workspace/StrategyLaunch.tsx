import { AllocationPreviewSection, collectInventoryQuantities, type AllocationPreview } from './AllocationPreviewSection'
import { useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchBacktestArchiveSummaries } from './backtestApi'
import { fetchWtpyArchive, type NativeReport } from './wtpyArchiveApi'
import { useWorkspaceAccess } from './workspaceAccess'
import { StrategyGroups, useStrategyGroups, type Definition } from './StrategyGroups'
import { formOptions, keepOperation, request, RunFields, runtimeTag, type Choice, type ControlAccess, type DeploymentTarget } from './WtRunControls'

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
export function singleBacktest(group: Definition | undefined, engine?: string) {
  return (engine !== undefined && engine !== 'cta') || (group?.auto_created && group.members.length === 0)
}

export function standalone(draft: Draft): Draft {
  const { group_id, group_revision, overrides, identities, ...inputs } = draft
  return inputs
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
  /** 分账账户快照和接管条件。 */ allocation_preview?: AllocationPreview | null
  /** 执行条件。 */ conditions: Record<string, boolean>
}
/** 三个入口共享清单和校验；回测与在线各自确认运行条件。 */
type Mode = 'manage' | 'online' | 'backtest'

export default function StrategyLaunch({ mode }: { /** 当前工作区。 */ mode: Mode }) {
  const location = useLocation()
  if (mode === 'manage') return <section className="workspace-page"><h1>策略管理</h1><Editor key={location.key} mode={mode} /></section>
  return <LaunchDetails key={location.key} mode={mode} />
}

function LaunchDetails({ mode }: { /** 运行模式。 */ mode: Mode }) {
  const [params] = useSearchParams()
  const [opened, setOpened] = useState(() => params.has('launch'))
  return <details className="surface-card run-summary" open={opened}
    onToggle={event => setOpened(event.currentTarget.open)}>
    <summary>{mode === 'online' ? '选择策略或组合启动在线' : '策略草稿与 CTA 组合回测'}</summary>
    {opened && <Editor mode={mode} />}
  </details>
}

function Editor({ mode }: { /** 目标模式。 */ mode: Mode }) {
  const { permissions } = useWorkspaceAccess()
  const backtestJobKey = useRef<{ /** 本次请求内容。 */ input: string; /** 重试复用的编号。 */ id: string } | undefined>(undefined)
  const directory = useStrategyGroups()
  const [params, setParams] = useSearchParams()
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
  const origin = carried ?? (restore ? source.data : undefined)
  const [transferred, setTransferred] = useState<Draft>()
  const testing = mode === 'backtest'
  const control = useQuery({ enabled: !testing, queryKey: ['strategy-control'], queryFn: ({ signal }) => request<ControlAccess>('strategy-control', 'GET', undefined, signal) })
  const catalogue = useQuery({ queryKey: ['backtest-runners'], queryFn: ({ signal }) => request<Choice[]>('backtest-jobs', 'GET', undefined, signal), enabled: testing })
  const drafts = useQuery({ queryKey: ['strategy-drafts'], queryFn: ({ signal }) => request<Record<string, Draft>>('strategy-control/drafts', 'GET', undefined, signal) })
  const choices = (testing ? catalogue.data : control.data?.strategies) ?? []
  const groups = directory.data?.groups ?? {}
  const [target, setTarget] = useState('')
  const engine = (id: string) => choices.find(choice => choice.id === id)?.engine
  const runtimeOf = (id?: string) => runtimeTag(choices.find(choice => choice.id === id)?.runtime)
  const groupRuntimeOf = (row?: Definition): 'wtgo' | 'wtpy' | 'unknown' => row?.runtime ? runtimeTag(row.runtime) : runtimeOf(row?.strategy)
  const isWtgoGroup = (row?: Definition) => !!row && (groupRuntimeOf(row) === 'wtgo'
    || row.members.some(member => member.strategy && runtimeOf(member.strategy) === 'wtgo'))
  const isUnknownRuntimeGroup = (row?: Definition) => !!row && groupRuntimeOf(row) === 'unknown'
  const options = Object.entries(groups).filter(([, row]) => !testing || (groupRuntimeOf(row) === 'wtpy' && !isWtgoGroup(row) && engine(row.strategy) === 'cta'
    && row.members.every(member => !member.strategy || engine(member.strategy) === 'cta')))
  const requested = target ? (target.startsWith('group:') ? target.slice(6) : '')
    : origin ? origin.group_id ?? '' : sourceGroup ?? ''
  const sourceStrategy = origin?.strategy ?? groups[requested]?.strategy ?? params.get('strategy')?.split('@')[0]
  const single = testing && !target && singleBacktest(groups[requested], sourceStrategy && engine(sourceStrategy))
  const incoming = single && origin ? standalone(origin) : origin
  const groupId = single ? '' : requested
  const group = groups[groupId]
  const strategy = group?.strategy ?? (target ? target.startsWith('strategy:') ? target.slice(9) : undefined : sourceStrategy ?? choices[0]?.id)
  const pinned = !target && (incoming?.version || params.get('strategy')?.split('@')[1])
  const item = choices.find(choice => choice.id === strategy && (!pinned || choice.strategy_version === pinned))
  const key = groupId ? 'group:' + groupId : 'strategy:' + strategy
  const savedDraft = drafts.data?.[key]
  const outdated = savedDraft && item && savedDraft.version !== item.strategy_version
  const draft = transferred || (!target && incoming) || (savedDraft?.version === item?.strategy_version
    && (!groupId || savedDraft?.group_revision === group?.revision) ? savedDraft : undefined)
  const primarySlot = !testing && groupId === control.data?.group_id && !group
  const missing = groupId && !directory.isPending && !group && !primarySlot && (testing || !control.isPending)
  const selectable = groupId ? options.some(([id]) => id === groupId) : !!item
  const selection = !selectable && pinned && !groupId ? key + '@' + pinned : key
  const inventory = useRef<HTMLFormElement>(null)
  const primary = useRef<HTMLFormElement>(null)
  const memberForms = useRef(new Map<string, HTMLFormElement>())
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<{ /** 目标。 */ result: Preview; /** 原请求。 */ body: Draft; /** 重试幂等键。 */ id: string }>()
  function choose(next: string) {
    backtestJobKey.current = undefined
    setTransferred(undefined); setTarget(next); setPreview(undefined); setMessage('')
  }
  function chooseGroup(id: string) {
    choose(id ? 'group:' + id : '')
    if (!id && sourceGroup) {
      const next = new URLSearchParams(params)
      next.delete('monitor_group')
      setParams(next, { replace: true })
    }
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
    ...members.map(({ member }) => ({ name: member.name, parameters: { ...member.parameters, ...draft?.overrides?.[member.name]?.parameters } })),
  ] : []
  const budgets = allocations.map(({ parameters }, index) =>
    [parameters?.initial_cash, parameters?.allocation_cash, index === 0 ? group?.primary_budget : null]
      .map(Number).find(value => Number.isFinite(value) && value > 0))
  const hasBudgets = budgets.length > 0 && budgets.every(Boolean)
  const unavailable = item?.unavailable || members.find(row => row.choice?.unavailable)?.choice?.unavailable
  const blocker = !testing && (control.data?.start_blocker || (control.data?.start_enabled === false || control.data?.enabled === false ? '当前未开放新启动' : null))
  const disabled = busy || !!unavailable || members.some(row => !row.choice)
  const onlineDenied = permissions?.strategy.enabled === false
  const backtestDenied = permissions?.backtest.enabled === false
  const wtgoGroupBacktestBlocked = mode === 'manage' && !!group && isWtgoGroup(group) && !singleBacktest(group, item?.engine)
  const unknownGroupBacktestBlocked = mode === 'manage' && !!group && isUnknownRuntimeGroup(group) && !singleBacktest(group, item?.engine)
  const wtgoBacktestTarget = testing && !!group && isWtgoGroup(group) && !selectable
  const unknownBacktestTarget = testing && !!group && isUnknownRuntimeGroup(group) && !selectable
  async function act(action: Mode | 'confirm') {
    if (action === 'manage' && drafts.isError) return
    if (disabled || (action === 'backtest' ? (backtestDenied || wtgoGroupBacktestBlocked || wtgoBacktestTarget || unknownGroupBacktestBlocked || unknownBacktestTarget) : onlineDenied || (action !== 'manage' && blocker))) return
    if (!item || stale || !primary.current?.reportValidity()) return
    const overrides: Record<string, Inputs> = Object.create(null)
    for (const { member, choice } of members) {
      const form = memberForms.current.get(member.name)
      if (!form?.reportValidity() || !choice) return
      overrides[member.name] = formOptions(choice, new FormData(form))
    }
    const data = new FormData(primary.current)
    const { slippage, ...options } = formOptions(item, data)
    const body = { ...options, strategy: item.id, version: item.strategy_version!, group_id: group ? groupId : undefined,
      group_revision: group?.revision, overrides }
    setBusy(true); setMessage('')
    try {
      if (action === 'confirm' && preview) {
        const { group_revision, ...input } = preview.body
        const { result } = preview
        const takeover = collectInventoryQuantities(result.allocation_preview, inventory.current)
        await request('strategy-control', 'POST', { ...input, tab_id: tab, action: 'start', operation_id: preview.id,
          ...takeover,
          expected_deployment_digest: result.deployment_digest, expected_execution_mode: result.execution_mode, preview_digest: result.preview_digest })
        keepOperation(result.group_id, preview.id)
        await Promise.all(['strategy-control', 'strategy-groups', 'operations-status'].map(key =>
          client.invalidateQueries({ queryKey: [key] })))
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
        const fees = Object.fromEntries(['commission_bps', 'minimum_fee', 'sell_tax_bps'].map(field => [field, Number(data.get(field))]))
        const weights = Object.fromEntries(allocations.map(({ name }) => [name, Number(data.get('weight:' + name))]))
        const { version, ...inputs } = body
        const payload = { ...inputs, strategy_version: version, slippage, start: data.get('start'), end: data.get('end'),
          ...(groupId ? { initial_capital: Number(data.get('capital')), fees, ...(data.has('allocate') ? { weights } : {}), data_source: 'wt_local' } : {}) }
        const input = JSON.stringify(payload)
        if (backtestJobKey.current?.input !== input) backtestJobKey.current = { input, id: crypto.randomUUID() }
        const job = backtestJobKey.current.id
        await request('backtest-jobs/' + job, 'PUT', payload)
        backtestJobKey.current = undefined
        void client.invalidateQueries({ queryKey: ['backtest-tasks'] })
        navigate('/backtests?' + new URLSearchParams({ strategy: item.id + '@' + version, job }))
      } else {
        const { group_revision, ...input } = body
        if (primarySlot) input.group_id = groupId
        const result = await request<Preview>('strategy-control/preview', 'POST', { ...input, tab_id: tab, action: 'start' })
        if (group_revision && result.effective.group_revision !== group_revision) throw Error('组定义已变化，请重新选择')
        setPreview({ result, body: { ...body, ...input }, id: crypto.randomUUID() })
      }
    } catch (error) { setMessage(error instanceof Error ? error.message : '请核对后重试') }
    finally { setBusy(false) }
  }
  if (!target && restore && !incoming) return <p role="status">{source.isError ? '来源记录无法恢复，请返回原详情重新选择。' : '正在恢复来源参数…'}</p>
  const targetQuery = testing ? catalogue : control
  const targetFailed = targetQuery.isError || (requested && directory.isError)
  const targetMissing = stale || missing || (testing && group && !selectable && !catalogue.isPending)
    || (!item && !targetQuery.isPending)
  const result = preview?.result
  const differences = draft && item ? Object.keys(draft.parameters).filter(field => !Object.hasOwn(item.parameters ?? {}, field)) : []
  for (const { member, choice } of members) {
    const prior = { ...member.parameters, ...draft?.overrides?.[member.name]?.parameters }
    if (prior && choice) for (const field of Object.keys(prior)) {
      if (!Object.hasOwn(choice.parameters ?? {}, field)) differences.push(member.name + '.' + field)
    }
  }
  if (requested && directory.isPending) return <p role="status">正在读取组合定义…</p>
  return <>
    {drafts.isError && <p role="alert">策略草稿读取失败，暂停保存。<button onClick={() => void drafts.refetch()}>重试</button></p>}
    {mode !== 'manage' && directory.isError && <p role="alert">组合目录读取失败。<button onClick={() => void directory.refetch()}>重试</button></p>}
    {!testing && control.isError && <p role="alert">策略控制信息读取失败。<button onClick={() => void control.refetch()}>重试</button></p>}
    {testing && catalogue.isError && <p role="alert">回测策略列表读取失败。<button onClick={() => void catalogue.refetch()}>重试</button></p>}
    {mode === 'manage' && <StrategyGroups directory={directory} selected={groupId} choose={chooseGroup} strategies={choices} enabled={!onlineDenied && !!control.data?.enabled} primary={control.data?.group_id} />}
    <section className="surface-card run-summary"><div className="run-actions"><label>运行目标<select value={selection} disabled={busy} onChange={event => choose(event.target.value)}>
      {!selectable && <option value={selection} disabled>（当前目标不可用，请重新选择）</option>}
      {choices.map(choice => <option key={choice.id} value={'strategy:' + choice.id}>[{runtimeTag(choice.runtime)}] {choice.name} · {choice.strategy_version}</option>)}
      {options.map(([id, row]) => <option key={id} value={'group:' + id}>组合 [{groupRuntimeOf(row)}] · {row.name} · {id}</option>)}
    </select></label></div>
    {draft && mode !== 'manage' && <p>已带入策略参数，运行条件请重新确认。模式差异：{differences.join('、') || '无'}</p>}
    {outdated && !draft && <p>已忽略旧版本草稿（{savedDraft.version}），当前使用默认配置</p>}
    {unavailable && <p role="alert">{unavailable}</p>}
    {blocker && <p role="alert">{blocker}</p>}
    {!testing && onlineDenied && <p>{permissions.strategy.reason || '缺少策略操作权限'}</p>}
    {mode !== 'online' && backtestDenied && <p>{permissions.backtest.reason || '缺少回测权限'}</p>}
    {targetFailed ? null : wtgoBacktestTarget ? <p role="alert">wtgo 策略组暂不支持联合回测，请按单策略分别回测</p> : unknownBacktestTarget ? <p role="alert">策略组运行时无法确认，请检查策略清单后再试</p> : targetMissing ? <p role="alert">本机缺少对应可执行版本或组合定义已变化，请重新选择。</p> :
      item && !drafts.isPending && <div key={key + group?.revision + item.strategy_version} onChange={() => { setPreview(undefined); backtestJobKey.current = undefined }}>
        <form ref={primary} className="bt-run-form" onSubmit={event => event.preventDefault()}><RunFields item={item} backtest={testing} draft={draft && { ...draft, values: draft.parameters }} />
          {testing && group && <><strong>正式行情 · 本地 DSB</strong>
            <label><input type="checkbox" name="allocate" defaultChecked={hasBudgets} />指定成员模拟本金比例（勾选后计算成员收益率）</label>
            {allocations.map(({ name }, index) => <label key={name}>{name} · 模拟权重
              <input type="number" min="0.000001" step="any" name={'weight:' + name} required
                defaultValue={hasBudgets ? budgets[index] : 1} /></label>)}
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
          {mode === 'manage' && <button disabled={disabled || onlineDenied || drafts.isError} onClick={() => void act('manage')}>保存草稿</button>}
          {mode !== 'online' && <button disabled={disabled || backtestDenied || wtgoGroupBacktestBlocked || unknownGroupBacktestBlocked} onClick={() => void act('backtest')}>{testing ? '提交回测任务' : '发起回测'}</button>}
          {!testing && <button disabled={disabled || onlineDenied || !!blocker} onClick={() => void act('online')}>{mode === 'manage' ? '启动在线' : '预览在线启动'}</button>}
        </div>
        {wtgoGroupBacktestBlocked && <p role="status">wtgo 策略组暂不支持联合回测，请按单策略分别回测</p>}
        {unknownGroupBacktestBlocked && <p role="status">策略组运行时无法确认，请检查策略清单后再试</p>}
      </div>}
    {result && !stale && <div className="run-confirmation"><h3>{result.auto_create ? '确认时自动建组' : result.reuse_auto ? '复用自动组' : '使用已登记组合'} · {result.group_id}</h3>
      <p><strong role={result.execution_mode === 'qmt_counter' ? 'alert' : undefined}>
        {{ read_only: '仅观察', local_paper: '本地仿真', qmt_counter: 'QMT 柜台 · 允许发送委托' }[result.execution_mode ?? 'read_only']}
      </strong> · [{runtimeTag(item?.runtime)}] {result.effective.strategy} @ {preview?.body.version}</p>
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
      <AllocationPreviewSection key={result.preview_digest} preview={result.allocation_preview} formRef={inventory} />
      <p>同策略在线组：{result.live_groups?.join('、') || '无'}</p>
      {result.existing_groups?.map(row => <button key={row.group_id} onClick={() => switchGroup(row.group_id)}>改用 {row.name}</button>)}
      <details><summary>技术详情</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify({ ...result.effective, conditions: result.conditions }, null, 2)}</pre></details>
      <button disabled={disabled || onlineDenied || !!blocker || result.allocation_preview?.status === 'error'} onClick={() => void act('confirm')}>确认启动在线</button></div>}
    {message && <p role="status">{message}</p>}
    </section>
  </>
}
