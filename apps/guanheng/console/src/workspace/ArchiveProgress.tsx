import { absoluteChinaTime } from '../components/RelativeTime'
import type { ArchiveProgressData } from './useArchiveStatus'
import './archive-progress.css'

const number = new Intl.NumberFormat('zh-CN')

export function ArchiveProgress({ progress }: { progress: ArchiveProgressData }) {
  const { trading_day, total_count, completed_count, pending_count, suspended_count = 0, no_data_count = 0, updated_at, history_only, retry } = progress
  const checked = completed_count + pending_count + suspended_count + no_data_count
  const percent = Math.floor(checked / total_count * 100)
  return <div className="archive-progress">
    <div className="archive-progress-heading">
      <span>{trading_day} · {retry ? '归档复核' : history_only ? 'QMT 历史补数' : '收盘归档'}</span>
      <strong>已检查 {number.format(checked)} / {number.format(total_count)} 项 · {percent}%</strong>
    </div>
    <progress aria-label="已检查归档项目" max={total_count} value={checked} />
    <dl>
      <div><dt>已完成</dt><dd>{number.format(completed_count)}</dd></div>
      {suspended_count > 0 && <div><dt>停牌</dt><dd>{number.format(suspended_count)}</dd></div>}
      {no_data_count > 0 && <div><dt>无数据</dt><dd>{number.format(no_data_count)}</dd></div>}
      <div><dt>本轮待补</dt><dd>{number.format(pending_count)}</dd></div>
      <div><dt>尚未检查</dt><dd>{number.format(total_count - checked)}</dd></div>
    </dl>
    <p>{progress.interrupted ? '归档中断 · 上次进度' : '按标的和周期计数'} · 回执更新于 <time dateTime={updated_at}>{absoluteChinaTime(updated_at)}</time></p>
  </div>
}
