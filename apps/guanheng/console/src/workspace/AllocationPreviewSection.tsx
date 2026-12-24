import type { Ref } from 'react'

/** 服务端核验的只读分账快照，资金单位为元。 */
export type AllocationPreview = {
  /** 新建、已有账本或查询失败。 */ status: 'ready' | 'existing' | 'error'
  /** 查询失败提示。 */ error?: string
  /** 可用资金，元。 */ available_cash?: number
  /** 本次所有成员的本金合计。 */ required_cash?: number
  /** 本金超过可用资金的金额。 */ cash_shortfall?: number
  /** 首次接管时固定账户快照。 */ inventory_baseline?: string
  /** 是否有可划入的存量。 */ requires_inventory?: boolean
  /** 柜台证券和允许接管的成员。 */ holdings?: {
    /** QMT 证券代码。 */ symbol: string
    /** 当前持仓股数。 */ quantity: number
    /** 当前可卖股数。 */ sellable: number
    /** 分账成员标识。 */ parts: { /** 账本内完整成员编号。 */ member: string }[]
  }[]
}

/** 校验整股数量与合计上限，接管请求和预览基线一起提交。 */
export function collectInventoryQuantities(preview: AllocationPreview | null | undefined, form: HTMLFormElement | null) {
  if (!preview) return {}
  if (preview.status === 'error') throw Error(preview.error || '分账预览失败，请重新预览')
  if (!form?.reportValidity()) throw Error('请核对接管股数')
  const inputs = new FormData(form)
  const quantities: Record<string, Record<string, number>> = Object.create(null)
  for (const row of preview.holdings ?? []) {
    let total = 0
    for (const { member } of row.parts) {
      const qty = Number(inputs.get(member + ':' + row.symbol))
      if (qty > 0) (quantities[member] ??= {})[row.symbol] = qty
      total += qty
    }
    if (total > row.quantity) throw Error(row.symbol + ' 接管合计超过账户持仓')
  }
  if (!preview.requires_inventory && !Object.keys(quantities).length) return {}
  if (!preview.inventory_baseline) throw Error('持仓基线缺失，请重新预览')
  return { inventory_baseline: preview.inventory_baseline, inventory_quantities: quantities }
}

/** 两个在线启动入口共用资金提示和首次持仓接管表单。 */
export function AllocationPreviewSection({ preview, formRef }: {
  /** 未启用分账时隐藏。 */ preview?: AllocationPreview | null
  /** 确认时读取当前表单。 */ formRef: Ref<HTMLFormElement>
}) {
  if (!preview) return null
  const { available_cash, required_cash, cash_shortfall } = preview
  const shortfall = cash_shortfall ?? (required_cash != null && available_cash != null
    ? Math.round((required_cash - available_cash) * 1000) / 1000 : 0)
  return <form ref={formRef} onSubmit={event => event.preventDefault()}>
    {preview.status === 'error' && <p role="alert">{preview.error || '分账预览失败，请重新预览'}</p>}
    {available_cash != null && <p>账户可用资金 {available_cash} 元</p>}
    {shortfall > 0 && <p role="alert">可用资金不足，分账本金缺口 {shortfall} 元。</p>}
    {preview.status === 'existing' && <p>沿用已有分账持仓</p>}
    {preview.holdings?.map(row => <fieldset key={row.symbol}>
      <legend>{row.symbol} 持仓 {row.quantity} 股 · 可卖 {row.sellable} 股</legend>
      {row.parts.map(({ member }) => <label key={member}>{member.split('/').at(-1)} 接管股数
        <input type="number" name={member + ':' + row.symbol} min={0} max={row.quantity} step={1} defaultValue={0} /></label>)}
    </fieldset>)}
  </form>
}
