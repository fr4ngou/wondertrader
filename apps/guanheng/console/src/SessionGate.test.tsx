import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import SessionGate from './SessionGate'
import { consoleFetch, setSessionProof } from './sessionApi'
import ManagementWorkspace from './workspace/management/ManagementWorkspace'

afterEach(() => {
  cleanup()
  setSessionProof()
  vi.unstubAllGlobals()
})

test('先登录再挂载业务，写入携带防伪令牌，401 清掉业务缓存和页面', async () => {
  const fetch = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === '/v1/auth/challenge') return Response.json({ configured: true, csrf: 'pre-login-proof' })
    if (path === '/v1/auth/login') return Response.json({ username: 'operator', csrf: 'user-proof', expires_in_seconds: 1800 })
    return Response.json({}, { status: 401 })
  })
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient()
  render(<QueryClientProvider client={client}>
    <SessionGate><p>业务内容</p></SessionGate>
  </QueryClientProvider>)

  expect(await screen.findByRole('heading', { name: '登录观衡' })).toBeVisible()
  expect(screen.queryByText('业务内容')).toBeNull()
  fireEvent.change(screen.getByLabelText('用户名'), { target: { value: 'operator' } })
  fireEvent.change(screen.getByLabelText('密码', { exact: true }), { target: { value: 'test fixture only' } })
  fireEvent.click(screen.getByRole('button', { name: '登录' }))
  expect(await screen.findByText('业务内容')).toBeVisible()
  const submitted = fetch.mock.calls.find(([path]) => path === '/v1/auth/login')?.[1]
  expect(new Headers(submitted?.headers).get('X-Guanheng-CSRF')).toBe('pre-login-proof')
  client.setQueryData(['test-business-data'], 'value')
  await consoleFetch('/admin/api/config', { method: 'PUT' })
  const write = fetch.mock.calls.find(([path]) => path === '/admin/api/config')?.[1]
  expect(new Headers(write?.headers).get('X-Guanheng-CSRF')).toBe('user-proof')
  await waitFor(() => expect(screen.queryByText('业务内容')).toBeNull())
  expect(client.getQueryData(['test-business-data'])).toBeUndefined()
  expect(await screen.findByText('会话已失效，请重新登录。')).toBeVisible()
})

test('旧服务或服务不可达时保留登录拦截', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>', { status: 200 })))
  render(<QueryClientProvider client={new QueryClient()}>
    <SessionGate><p>业务内容</p></SessionGate>
  </QueryClientProvider>)
  expect(await screen.findByRole('heading', { name: '无法连接观衡' })).toBeVisible()
  expect(screen.queryByText('业务内容')).toBeNull()
})

test.each([true, false])('管理页面提供登录设置（本机管理入口 %s）', async managementAvailable => {
  const fetch = vi.fn(async (path: string, _init?: RequestInit) => {
    if (path === '/v1/auth/session') return Response.json({
      username: 'operator', csrf: 'user-proof', expires_in_seconds: 1800, management_available: managementAvailable,
    })
    if (path === '/v1/auth/password' || path === '/v1/auth/logout-all') return Response.json({ signed_out: true })
    return Response.json({}, { status: 503 })
  })
  vi.stubGlobal('fetch', fetch)
  render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={[managementAvailable ? '/management' : '/management?tab=logs']}>
      <SessionGate><ManagementWorkspace /></SessionGate>
    </MemoryRouter>
  </QueryClientProvider>)

  const security = await screen.findByRole('link', { name: '登录与安全' })
  if (managementAvailable) fireEvent.click(security)
  expect(security).toHaveAttribute('aria-current', 'page')
  expect(screen.getByText('当前用户 operator')).toBeVisible()
  expect(screen.queryByRole('button', { name: /登录与安全/ })).toBeNull()

  if (managementAvailable) {
    fireEvent.change(screen.getByLabelText('当前密码'), { target: { value: 'fixture old password' } })
    fireEvent.change(screen.getByLabelText('新密码'), { target: { value: 'fixture new password' } })
    fireEvent.click(screen.getByRole('button', { name: '修改密码并退出全部设备' }))
    expect(fetch).toHaveBeenCalledWith('/v1/auth/password', expect.objectContaining({
      body: JSON.stringify({ current_password: 'fixture old password', new_password: 'fixture new password' }),
      headers: new Headers({ 'Content-Type': 'application/json', 'X-Guanheng-CSRF': 'user-proof' }),
    }))
  } else {
    expect(screen.queryByRole('link', { name: '日志与诊断' })).toBeNull()
    expect(fetch.mock.calls.some(([path]) => path.startsWith('/admin/'))).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '退出全部设备' }))
    expect(fetch).toHaveBeenCalledWith('/v1/auth/logout-all', expect.objectContaining({
      headers: new Headers({ 'X-Guanheng-CSRF': 'user-proof' }),
    }))
  }
  expect(await screen.findByRole('heading', { name: '登录观衡' })).toBeVisible()
})
