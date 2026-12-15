export type ReplaySample = { metric: 'net' | 'floating' | 'equity'; points: [string, number][]; percent: number }

export function replayTime(t: string) {
  return t.slice(0, 4) + '-' + t.slice(4, 6) + '-' + t.slice(6, 8) + (t.length > 8 ? ' ' + t.slice(8, 10) + ':' + t.slice(10, 12) : '')
}

export function ReplayProgress({ sample }: { sample: ReplaySample }) {
  const { points, metric, percent } = sample
  if (!Array.isArray(points) || !points.length || points.length > 300 || !['net', 'floating', 'equity'].includes(metric) ||
      !Number.isFinite(percent) || !points.every(row => Array.isArray(row) && typeof row[0] === 'string' && Number.isFinite(row[1]))) return null
  const values = points.map(p => p[1])
  const low = Math.min(...values), high = Math.max(...values)
  const [time, latest] = points.at(-1)!
  const line = values.map((v, i) => [4 + i / Math.max(1, values.length - 1) * 352,
    high === low ? 40 : 74 - (v - low) / (high - low) * 68].join(',')).join(' ')
  return <section aria-label="回放进度" style={{ maxWidth: '36rem' }}>
    <div>已回放至 {replayTime(time)} · 区间进度约 {percent}%</div>
    <progress aria-label="回放时间进度" value={percent} max={100} style={{ width: '100%', accentColor: 'var(--accent)' }} />
    <div>{{ net: '策略累计净盈亏', equity: '策略动态权益', floating: '当前持仓浮盈亏' }[metric]} {latest.toLocaleString('zh-CN', { maximumFractionDigits: 4 })} 元</div>
    {points.length > 1 && <svg viewBox="0 0 360 80" role="img" aria-label={metric === 'equity' ? '运行中权益曲线' : '运行中盈亏曲线'} width="100%">
      <polyline points={line} fill="none" stroke="var(--accent)" strokeWidth="1.5" />
    </svg>}
    <small>{metric === 'floating' ? 'HFT 仅返回持仓浮盈亏，不含平仓和手续费。' : ''}按回放时刻采样，最终以结算报告为准。</small>
  </section>
}
