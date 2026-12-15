import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import BacktestShelf from './BacktestShelf'
import type { ArchiveEntry } from './backtestApi'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const record = { key: '1'.repeat(32), run_id: '2'.repeat(32), strategy: 'hft_if', revision: '3'.repeat(32),
  archived: false, started_at: '2026-10-01T13:05:44', archived_at: null, receipt_sha256: null }
const digest = '4'.repeat(64)

function mount() {
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><BacktestShelf entries={[{ run_id: record.run_id, receipt_sha256: digest } as ArchiveEntry]} /></QueryClientProvider>)
  fireEvent.click(screen.getByText('归档管理'))
}

test('按完成摘要与版本二次确认归档，支持恢复', async () => {
  let archived = false
  const post = vi.fn()
  vi.stubGlobal('fetch', vi.fn(async (_path, init) => {
    if (init.method === 'POST') {
      post(JSON.parse(init.body))
      archived = !archived
      return Response.json({ run_id: record.run_id, archived })
    }
    return Response.json({ items: [archived ? { ...record, archived, receipt_sha256: digest, revision: '5'.repeat(32) } : record], skipped: 0 })
  }))
  mount()
  fireEvent.click(await screen.findByRole('button', { name: '归档' }))
  expect(post).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '确认归档' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'archive', run_id: record.run_id, receipt_sha256: digest, revision: record.revision }))
  await screen.findByText('暂无可归档报告。')
  fireEvent.change(screen.getByLabelText('报告范围'), { target: { value: 'archived' } })
  fireEvent.click(await screen.findByRole('button', { name: '恢复' }))
  fireEvent.click(screen.getByRole('button', { name: '确认恢复' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith({ action: 'restore', run_id: record.run_id, receipt_sha256: digest, revision: '5'.repeat(32) }))
  await screen.findByText('暂无已归档报告。')
})
