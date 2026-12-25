import { afterEach, expect, test, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import SessionGate from './SessionGate'
import { consoleFetch, setSessionProof } from './sessionApi'
import ManagementWorkspace from './workspace/management/ManagementWorkspace'

afterEach(() => {
  cleanup()
  localStorage.removeItem('guanheng.remember-password')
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

test.each([false, true])('登录成功后按选择请求浏览器保存密码（勾选 %s）', async remember => {
  const store = vi.fn().mockRejectedValue(new Error('用户取消保存'))
  vi.stubGlobal('navigator', { credentials: { store } })
  vi.stubGlobal('PasswordCredential', class {
    constructor(fields: object) { Object.assign(this, fields) }
  })
  const login = vi.fn()
    .mockResolvedValueOnce(Response.json({ detail: '登录失败' }, { status: 401 }))
    .mockResolvedValueOnce(Response.json({ username: 'operator', csrf: 'proof', expires_in_seconds: 1800 }))
  vi.stubGlobal('fetch', async (path: string, options?: RequestInit) => {
    if (path === '/v1/auth/challenge') return Response.json({ configured: true, csrf: 'proof' })
    if (path === '/v1/auth/login') return login(JSON.parse(String(options?.body)))
    return Response.json({}, { status: 401 })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <SessionGate><p>业务内容</p></SessionGate>
  </QueryClientProvider>)
  const choice = await screen.findByLabelText('记住密码')
  expect(choice).not.toBeChecked()
  if (remember) fireEvent.click(choice)
  fireEvent.change(screen.getByLabelText('用户名'), { target: { value: 'operator' } })
  fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'wrong' } })
  const submit = screen.getByRole('button', { name: '登录' })
  fireEvent.click(submit)
  await screen.findByText('登录失败')
  expect(store).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'fixture password' } })
  fireEvent.click(submit)
  expect(await screen.findByText('业务内容')).toBeVisible()
  expect(login).toHaveBeenLastCalledWith({ username: 'operator', password: 'fixture password' })
  expect(store).toHaveBeenCalledTimes(remember ? 1 : 0)
  expect(localStorage.getItem('guanheng.remember-password')).toBe(remember ? '1' : null)
  if (remember) {
    expect(store).toHaveBeenCalledWith({ id: 'operator', password: 'fixture password' })
    expect(await screen.findByText(/浏览器未能保存密码/)).toBeVisible()
  }
})

function openLogin(get: () => Promise<unknown>) {
  vi.stubGlobal('navigator', { credentials: { get, store: vi.fn() } })
  vi.stubGlobal('PasswordCredential', class {})
  const fetch = vi.fn(async (_path: string) => new Response('', { status: 401 }))
  vi.stubGlobal('fetch', fetch)
  render(<QueryClientProvider client={new QueryClient()}>
    <SessionGate><p>业务内容</p></SessionGate>
  </QueryClientProvider>)
  return fetch
}

const saved = { type: 'password', id: 'operator', password: 'fixture password' }

test('重新打开时按偏好填充，仍需手动提交。取消后下次不请求', async () => {
  localStorage.setItem('guanheng.remember-password', '1')
  const get = vi.fn().mockResolvedValue(saved)
  const fetch = openLogin(get)
  expect(await screen.findByLabelText('记住密码')).toBeChecked()
  expect(await screen.findByDisplayValue(saved.id)).toBeVisible()
  expect(screen.getByLabelText('密码')).toHaveValue(saved.password)
  expect(get).toHaveBeenCalledWith(expect.objectContaining({ password: true, mediation: 'optional' }))
  expect(fetch.mock.calls.some(([path]) => path === '/v1/auth/login')).toBe(false)
  fireEvent.click(screen.getByLabelText('记住密码'))
  cleanup()
  openLogin(get)
  expect(await screen.findByLabelText('记住密码')).not.toBeChecked()
  expect(screen.getByLabelText('密码')).toHaveValue('')
  expect(get).toHaveBeenCalledTimes(1)
})

test.each(['输入', '取消', '显示'])('迟到的密码不会覆盖用户操作 %s', async action => {
  localStorage.setItem('guanheng.remember-password', '1')
  let finish!: (value: typeof saved) => void
  const get = vi.fn(() => new Promise<typeof saved>(resolve => { finish = resolve }))
  openLogin(get)
  await waitFor(() => expect(get).toHaveBeenCalledOnce())
  if (action === '输入') fireEvent.input(screen.getByLabelText('用户名'), { target: { value: 'other' } })
  else fireEvent.click(screen.getByLabelText(action === '取消' ? '记住密码' : '显示密码'))
  await act(async () => finish(saved))
  expect(screen.getByLabelText('用户名')).toHaveValue(action === '输入' ? 'other' : '')
  expect(screen.getByLabelText('密码')).toHaveValue('')
})

test.each([true, false])('浏览器未返回密码时保留手动登录，抛错 %s', async failed => {
  localStorage.setItem('guanheng.remember-password', '1')
  openLogin(async () => {
    if (failed) throw new Error('denied')
    return null
  })
  expect(await screen.findByText('未填充密码')).toBeVisible()
  expect(screen.queryByText(/勾选后/)).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '选择账号' })).toBeEnabled()
  fireEvent.input(screen.getByLabelText('用户名'), { target: { value: 'manual' } })
  expect(screen.queryByText('未填充密码')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '登录' })).toBeEnabled()
})

test('首次没有凭据时可手动选择，到账后移除提示', async () => {
  localStorage.setItem('guanheng.remember-password', '1')
  const get = vi.fn().mockResolvedValueOnce(null).mockResolvedValueOnce(saved)
  openLogin(get)
  fireEvent.click(await screen.findByRole('button', { name: '选择账号' }))
  expect(await screen.findByDisplayValue(saved.id)).toBeVisible()
  expect(get).toHaveBeenLastCalledWith(expect.objectContaining({ mediation: 'required' }))
  expect(screen.queryByText('未填充密码')).not.toBeInTheDocument()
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

test('30 天长效会话不会因 setTimeout 32 位溢出导致无限核验闪烁', async () => {
  const MAX_INT32_MS = 2_147_483_647
  const timeoutSpy = vi.spyOn(window, 'setTimeout')
  const fetch = vi.fn(async (path: string) => {
    if (path === '/v1/auth/session') {
      return Response.json({ username: 'operator', csrf: 'user-proof', expires_in_seconds: 30 * 24 * 3600 })
    }
    return Response.json({}, { status: 404 })
  })
  vi.stubGlobal('fetch', fetch)

  render(<QueryClientProvider client={new QueryClient()}>
    <SessionGate><p>业务内容</p></SessionGate>
  </QueryClientProvider>)

  expect(await screen.findByText('业务内容')).toBeVisible()
  expect(screen.queryByText('正在核验登录状态…')).toBeNull()
  const sessionCalls = fetch.mock.calls.filter(([path]) => path === '/v1/auth/session')
  expect(sessionCalls).toHaveLength(1)
  for (const [, delay] of timeoutSpy.mock.calls) {
    if (typeof delay === 'number') expect(delay).toBeLessThanOrEqual(MAX_INT32_MS)
  }
  timeoutSpy.mockRestore()
})
