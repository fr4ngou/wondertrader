import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { request, runtimeTag, type Choice } from './WtRunControls'

/** 目录中的成员输入，未指定策略时继承主策略。 */
type Member = {
  /** 实例名称。 */ name: string
  /** 可选独立清单。 */ strategy?: string
  /** 本地执行版本。 */ version?: string
  /** 覆盖交易标的。 */ instruments?: string[]
  /** 基准。 */ benchmarks?: string[]
  /** 参数覆盖。 */ parameters?: Record<string, unknown>
}
/** 已保存的受管组合及自动启停状态。 */
export type Definition = {
  /** 组合显示名。 */ name: string
  /** 主策略编号。 */ strategy: string
  /** 运行时。 */ runtime?: 'wtpy' | 'wtgo' | 'unknown'
  /** 乐观锁版本。 */ revision: string
  /** 主策略以外的实例。 */ members: Member[]
  /** 主策略在线分账本金，元，仅供回测权重初始化。 */ primary_budget?: number | null
  /** 首次独立启动时登记。 */ auto_created?: boolean
  /** 异常重启开关。 */ guard: boolean
  /** 星期日到星期六的执行掩码。 */ weekdays: string
  /** 定时启动。 */ start?: string
  /** 定时停止。 */ stop?: string
  /** 最近调度提示。 */ alert?: string
  /** 已授权调度。 */ armed?: boolean
}
/** 授权槽和组合定义。 */
type Directory = {
  /** 监控授权编号。 */ slots: string[]
  /** 按槽位索引。 */ groups: Record<string, Definition>
}

export function useStrategyGroups() {
  return useQuery({ queryKey: ['strategy-groups'], queryFn: ({ signal }) =>
    request<Directory>('strategy-control/groups', 'GET', undefined, signal), refetchInterval: 10000, retry: false })
}

export function StrategyGroups({ directory, selected, primary, choose, strategies, enabled, onDefinitionChange }: {
  directory: ReturnType<typeof useStrategyGroups>
  selected?: string; primary?: string | null; choose: (id: string, strategy?: string) => void
  strategies: Choice[]; enabled: boolean; onDefinitionChange?: () => void
}) {
  const [draft, setDraft] = useState<{ group: string; original?: Definition }>()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [template, setTemplate] = useState('')
  const [members, setMembers] = useState<Member[]>([])
  const mounted = useRef(false)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  const groups = directory.data?.groups ?? {}
  const slots = directory.data?.slots ?? []
  const id = selected || primary || ''
  const current = groups[id]
  const free = slots.filter(g => !Object.hasOwn(groups, g))
  const original = draft?.original
  const item = strategies.find(s => s.id === template)
  const groupRuntime = (row?: Definition) => row?.runtime ? runtimeTag(row.runtime) : runtimeTag(strategies.find(s => s.id === row?.strategy)?.runtime)
  const templateIsCta = !!item && (!item.engine || item.engine === 'cta')
  const eligibleForRow = (rowIndex: number | null) => {
    const used = new Set<string>([
      template,
      ...members.filter((_, idx) => idx !== rowIndex).map(m => m.strategy || template),
    ])
    return strategies.filter(
      s => (!s.engine || s.engine === 'cta')
        && runtimeTag(s.runtime) === runtimeTag(item?.runtime)
        && (Boolean(s.multi_instance) || !used.has(s.id)),
    )
  }
  function edit(group: string, row?: Definition) {
    setDraft({ group, original: row })
    setTemplate(row?.strategy ?? strategies[0]?.id ?? '')
    setMembers(row?.members ?? [])
    setMessage('')
    setRemoving(false)
  }
  async function save(data?: FormData) {
    if (!draft || busy) return
    setBusy(true)
    setMessage('')
    try {
      const group = data ? String(data.get('group')) : draft.group
      const path = 'strategy-control/groups/' + encodeURIComponent(group)
      if (data) {
        await request(path, 'PUT', { name: data.get('name'), revision: original?.revision ?? '', strategy: template,
          guard: data.has('guard'), start: data.get('start') || null, stop: data.get('stop') || null,
          weekdays: Array.from({ length: 7 }, (_, i) => data.has('day' + i) ? '1' : '0').join(''),
          members: members.map((_, i) => {
            const parameters = JSON.parse(String(data.get('params' + i) ?? '').trim() || '{}')
            if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters)) throw new SyntaxError()
            if (data.has('cash' + i)) parameters.initial_cash = Number(data.get('cash' + i))
            const { version, ...member } = members[i]
            const memberStrategyId = (data.has('strategy' + i) && String(data.get('strategy' + i)))
              ? String(data.get('strategy' + i))
              : (member.strategy || template)
            return { ...member, ...(memberStrategyId ? { strategy: memberStrategyId } : {}), name: data.get('id' + i), instruments: [data.get('code' + i)], parameters }
          }) })
      } else await request(path + '?revision=' + encodeURIComponent(original!.revision), 'DELETE')
      onDefinitionChange?.()
      setDraft(undefined)
      await directory.refetch()
      if (mounted.current) choose(data ? group : '', data ? template : undefined)
    } catch (error) {
      setMessage(error instanceof SyntaxError ? '成员参数须为 JSON 对象' : error instanceof Error ? error.message : '保存失败')
    } finally { setBusy(false) }
  }
  if (directory.isError) return <p role="alert">无法核对组合授权。<button onClick={() => void directory.refetch()}>重试</button></p>
  if (!slots.length && !Object.keys(groups).length) return null
  return <section className="surface-card run-summary" aria-label="组合管理">
    <div className="run-actions">
      <label>受管组合<select value={id} disabled={busy || !!draft} onChange={e => choose(e.target.value, groups[e.target.value]?.strategy)}>
        {primary && !groups[primary] && <option value={primary}>默认组 · {primary}</option>}
        {selected && selected !== primary && !groups[selected] && <option value={selected}>{selected}</option>}
        {Object.entries(groups).map(([g, row]) => <option key={g} value={g}>{row.name} [{groupRuntime(row)}] · {g}</option>)}
      </select></label>
      {current && <span>{current.strategy} [{groupRuntime(current)}] · {1 + current.members.length} 个成员</span>}
      {!draft && enabled && <><button disabled={!free.length} onClick={() => edit(free[0])}>新建组合</button>
        {current && <button onClick={() => edit(id, current)}>编辑组合</button>}</>}
    </div>
    {Object.entries(groups).map(([g, row]) => row.alert && <p key={g} role="alert">{row.name} · {row.alert}</p>)}
    {current && (current.start || current.stop || current.guard) && <p>北京时间 · {current.start && current.start+' 启动 '}{current.stop && current.stop+' 停止 '}
      {current.guard && '异常守护 '}{current.armed ? '已启用' : '待手动确认启动'}</p>}
    {draft && <form className="bt-run-form" onSubmit={e => { e.preventDefault(); void save(new FormData(e.currentTarget)) }}>
      <fieldset disabled={busy}><legend>组合定义</legend>
        <label>授权编号<select name="group" defaultValue={draft.group}>{(original ? [draft.group] : free).map(g => <option key={g}>{g}</option>)}</select></label>
        <label>组合名称<input name="name" required maxLength={48} defaultValue={original?.name} /></label>
        <label>策略模板<select value={template} required onChange={e => { setTemplate(e.target.value); setMembers([]) }}>
          {strategies.map(s => <option key={s.id} value={s.id}>[{runtimeTag(s.runtime)}] {s.name} · {s.engine}</option>)}</select></label>
        {templateIsCta && eligibleForRow(null).length > 0 && members.length < 15 && <button type="button"
          onClick={() => {
            const next = eligibleForRow(null)
            if (!next.length) return
            const defaultStrat = item?.multi_instance ? template : next[0].id
            const nextChoice = strategies.find(s => s.id === defaultStrat) ?? item
            setMembers([...members, {
              name: '',
              strategy: defaultStrat,
              instruments: nextChoice?.instruments ? [...nextChoice.instruments] : item?.instruments,
            }])
          }}>添加策略实例</button>}
      </fieldset>
      {members.map((m, i) => {
        const memberStrategyId = m.strategy || template
        const rowEligible = eligibleForRow(i)
        const isAvailable = rowEligible.some(s => s.id === memberStrategyId)
        const memberChoice = strategies.find(s => s.id === memberStrategyId) ?? item
        const fieldKey = `${i}:${memberStrategyId}`
        return <fieldset key={i} disabled={busy}><legend>成员 {i+2} · 共用账户，未填参数沿用模板默认值</legend>
          {(rowEligible.length > 1 || !isAvailable) && <label>成员策略<select name={'strategy'+i} value={memberStrategyId}
            onChange={e => {
              const nextId = e.target.value
              const nextChoice = strategies.find(s => s.id === nextId)
              const prevDefault = memberChoice?.instruments
              const rawDomCode = (e.currentTarget.form?.elements.namedItem('code' + i) as HTMLInputElement | null)?.value?.trim()
              setMembers(members.map((row, idx) => {
                if (idx !== i) return row
                const cur = rawDomCode && rawDomCode !== row.instruments?.[0] ? [rawDomCode] : row.instruments
                const matchesDefault = !cur?.length || (!!prevDefault?.length && cur.length === prevDefault.length && cur.every((v, k) => v === prevDefault[k]))
                return {
                  ...row,
                  strategy: nextId,
                  parameters: undefined,
                  instruments: matchesDefault ? (nextChoice?.instruments ? [...nextChoice.instruments] : undefined) : cur,
                }
              }))
            }}>
            {!isAvailable && <option value={memberStrategyId} disabled>{memberStrategyId}（当前不可用）</option>}
            {rowEligible.map(s => <option key={s.id} value={s.id}>[{runtimeTag(s.runtime)}] {s.name}</option>)}
          </select></label>}
          <label>成员编号<input name={'id'+i} required defaultValue={m.name} pattern="[a-zA-Z][a-zA-Z0-9_]{0,39}" /></label>
          <label>WT 标的<input key={fieldKey} name={'code'+i} required defaultValue={m.instruments?.[0]} /></label>
          {memberChoice?.parameters?.initial_cash && <label>本地仿真分账初始资金（元）<input key={fieldKey} type="number" name={'cash'+i}
            min="0" step="0.01" required defaultValue={Number(m.parameters?.initial_cash ?? memberChoice?.parameters?.initial_cash?.default ?? 0)} /></label>}
          <label>参数覆盖（JSON）<input key={fieldKey} name={'params'+i} defaultValue={JSON.stringify(memberChoice?.parameters?.initial_cash
            ? { ...m.parameters, initial_cash: undefined } : m.parameters ?? {})} /></label>
          {i === members.length-1 && <button type="button" onClick={() => setMembers(members.slice(0, -1))}>移除成员</button>}
        </fieldset>
      })}
      <fieldset disabled={busy}><legend>定时与守护 · 北京时间</legend>
        {Array.from('日一二三四五六').map((day, i) => <label key={day}>周{day}<input type="checkbox" name={'day'+i} defaultChecked={(original?.weekdays ?? '0111110')[i] === '1'} /></label>)}
        <label>启动时间<input name="start" type="time" defaultValue={original?.start ?? ''} /></label>
        <label>停止时间<input name="stop" type="time" defaultValue={original?.stop ?? ''} /></label>
        <label>异常重启一次<input type="checkbox" name="guard" defaultChecked={original?.guard} /></label>
        <small>首次手动启动后生效，手动停止即解除。实盘需启用托管采集，仅支持正常收盘后次交易日恢复，请关闭异常重启。</small>
      </fieldset>
      {message && <p role="alert">{message}</p>}
      <button disabled={busy || !enabled}>保存组合</button>
      <button type="button" disabled={busy} onClick={() => setDraft(undefined)}>取消</button>
      {original && <button type="button" disabled={busy || !enabled} onClick={() => removing ? void save() : setRemoving(true)}>
        {removing ? '确认删除登记并保留运行文件' : '删除组合'}</button>}
    </form>}
  </section>
}
