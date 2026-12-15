import { useMemo, useState } from 'react'
import { replayTime } from './ReplayProgress'
import type { ReplayData } from './wtpyArchiveApi'

const PAGE = 64

/** 按成交编号跳到原生表格分页，避免把同一个标的的所有成交装入浏览器。 */
export function ReplayCandles({ replay, day, markers, onSelect }: {
  replay: ReplayData; day: string; markers: boolean; onSelect: (day: number, first?: number, locate?: boolean) => void
}) {
  const codes = Object.keys(replay.series)
  const [symbol, setSymbol] = useState(codes[0])
  const [selected, setSelected] = useState('')
  const { bars, markers: actions } = replay.series[symbol] ?? replay.series[codes[0]]
  const choices = useMemo(() => Object.entries(actions).map(([stamp, row]) =>
    <option key={stamp} value={stamp}>{replayTime(stamp)} · 买 {row.buy} / 卖 {row.sell}</option>), [actions])
  const selectedIndex = bars.findIndex(row => row[0] === selected && selected.startsWith(day))
  const dayIndex = bars.findIndex(row => row[0].startsWith(day))
  const index = selectedIndex >= 0 ? selectedIndex : dayIndex
  const cursor = index >= 0 ? index : bars.length - 1
  const start = Math.max(0, Math.min(bars.length - PAGE, cursor - PAGE / 2))
  const visible = bars.slice(start, start + PAGE)
  const min = Math.min(...visible.map(row => row[3])), max = Math.max(...visible.map(row => row[2]))
  const y = (v: number) => min === max ? 96 : 166 - 140 * (v - min) / (max - min)
  const stride = 720 / visible.length
  const width = Math.min(14, stride * .66)
  const [time, open, high, low, close] = bars[cursor]
  const item = actions[time]
  function pick(i: number, locate = false) {
    const stamp = bars[i][0]
    setSelected(stamp)
    onSelect(Number(stamp.slice(0, 8)), actions[stamp]?.first, locate)
  }
  return <section className="bt-chart-panel" aria-label="回放行情与成交">
    <h2>回放 K 线与买卖点</h2>
    <div className="run-actions">
      <label>标的 <select value={symbol} onChange={e => { setSymbol(e.target.value); setSelected(''); onSelect(Number(day)) }}>
        {codes.map(code => <option key={code}>{code}</option>)}
      </select></label>
      <span>{{ d1: '日线', tick: 'Tick 合成 1 分钟', m1: '1 分钟', m5: '5 分钟' }[replay.period]} · 回放原价</span>
      <button type="button" disabled={cursor === 0} onClick={() => pick(Math.max(0, cursor - PAGE))}>更早</button>
      <button type="button" disabled={cursor === bars.length - 1} onClick={() => pick(Math.min(bars.length - 1, cursor + PAGE))}>较新</button>
      <label>成交时刻 <select value={item ? time : ''} onChange={e => e.target.value && pick(bars.findIndex(b => b[0] === e.target.value))}>
        <option value="">选择买卖点</option>
        {choices}
      </select></label>
    </div>
    <svg width="100%" style={{ display: 'block', maxHeight: 340 }} viewBox="0 0 820 210" role="group" aria-label="原价 K 线">
      {[max, (max + min) / 2, min].map((price, i) => <g key={i}>
        <path d={'M78 ' + (26 + i * 70) + 'h720'} stroke="var(--line)" />
        <text x="2" y={30 + i * 70} fontSize="12" fill="var(--muted)">{Number(price.toPrecision(6))}</text>
      </g>)}
      {visible.map(([stamp, o, h, l, c], i) => {
        const color = c >= o ? '#d94b51' : '#098865'
        const x = 78 + stride * (i + .5)
        const action = markers ? actions[stamp] : null
        return <g key={stamp} role="button" tabIndex={0} aria-label={replayTime(stamp)} aria-pressed={stamp === time}
          style={{ cursor: 'pointer' }} onClick={() => pick(start + i)}
          onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(start + i) } }}>
          <title>{replayTime(stamp)} 开 {o} 高 {h} 低 {l} 收 {c}</title>
          <rect x={x - stride / 2} width={stride} height={190} fill={stamp === time ? 'var(--accent)' : 'transparent'} opacity=".12" />
          <line x1={x} x2={x} y1={y(h)} y2={y(l)} stroke={color} />
          <rect x={x - width / 2} y={y(Math.max(o, c))} width={width} height={Math.max(1, Math.abs(y(o) - y(c)))} fill={color} />
          {action && action.buy > 0 && <text x={x} y={y(l) + 15} textAnchor="middle" fill="#d94b51" fontSize="12">买</text>}
          {action && action.sell > 0 && <text x={x} y={y(h) - 7} textAnchor="middle" fill="#098865" fontSize="12">卖</text>}
        </g>
      })}
      <text x={78} y={205} fontSize="12" fill="var(--muted)">{replayTime(visible[0][0])}</text>
      <text x={798} y={205} textAnchor="end" fontSize="12" fill="var(--muted)">{replayTime(visible.at(-1)![0])}</text>
    </svg>
    <p>{index < 0 && '所选日期无行情，显示最近一根。'}{replayTime(time)} · 开 {open}　高 {high}　低 {low}　收 {close}
      {item && <>　买 {item.buy} 笔　卖 {item.sell} 笔 <button type="button" onClick={() => pick(cursor, true)}>定位第 {item.first + 1} 笔成交</button></>}</p>
    {replay.unmatched > 0 && <p className="bt-muted">共 {replay.unmatched} 笔成交缺少对应 K 线，详见逐笔成交表。</p>}
  </section>
}
