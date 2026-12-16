import { useState } from 'react'

/** 定时轮询静默更新。手动刷新可以加入在途查询，只有用户发起的操作需要按钮反馈。 */
export function useReadRefresh(query: {
  isLoading: boolean
  refetch: (options: { cancelRefetch: boolean }) => Promise<unknown>
}) {
  const [manual, setManual] = useState(false)
  async function refresh() {
    setManual(true)
    try {
      await query.refetch({ cancelRefetch: false })
    } finally {
      setManual(false)
    }
  }
  return { busy: query.isLoading || manual, refresh }
}
