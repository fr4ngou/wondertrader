import { absoluteChinaTime } from '../components/RelativeTime'

/** 只展示数据来源的时间，不能用浏览器发起轮询的时间代替。 */
export function LastUpdate({ at }: { at: string }) {
  return <small className="workspace-last-update" aria-live="off">
    最后更新 <time dateTime={at}>{absoluteChinaTime(at)}</time>
  </small>
}
