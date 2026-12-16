import { type FormEvent, type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { consoleFetch, sessionExpired, setSessionProof } from './sessionApi'
import './session.css'

type Session = { username: string; csrf: string; expires_in_seconds: number }
type State = 'checking' | 'unavailable' | 'sign-in' | 'ready' | 'development'
type Change = 'password' | 'logout' | 'logout-all'

async function authRequest(path: string, options?: RequestInit) {
  return fetch('/v1/auth/' + path, {
    cache: 'no-store', redirect: 'error', credentials: 'same-origin',
    signal: AbortSignal.timeout(8000), ...options,
  }).catch(() => {
    throw new Error('无法连接观衡服务端，请检查网络后重试。')
  })
}

async function errorMessage(response: Response) {
  const error = await response.json().catch(() => null)
  return typeof error?.detail === 'string' ? error.detail : '观衡服务暂时无法完成请求。'
}

export default function SessionGate({ children }: { children: ReactNode }) {
  const client = useQueryClient()
  const [state, setState] = useState<State>('checking')
  const [session, setSession] = useState<Session>()
  const expires = useRef(0)
  const [covered, setCovered] = useState(false)
  const [configured, setConfigured] = useState<boolean>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [visiblePassword, setVisiblePassword] = useState(false)
  const epoch = useRef(0)
  const lastActivity = useRef(0)
  const channel = useRef<BroadcastChannel | null>(null)

  const accept = useCallback((value: Session) => {
    setSessionProof(value.csrf)
    expires.current = performance.now() + value.expires_in_seconds * 1000
    setSession(value)
    setState('ready')
    setCovered(false)
  }, [])

  const clear = useCallback(() => {
    epoch.current++
    setSessionProof()
    client.clear()
    setSession(undefined)
    setSettingsOpen(false)
    setVisiblePassword(false)
    setCovered(false)
    setState('sign-in')
  }, [client])

  const check = useCallback(async () => {
    const attempt = ++epoch.current
    try {
      const response = await authRequest('session')
      if (attempt !== epoch.current) return
      if (response.status === 401) {
        clear()
        return
      }
      if (!response.ok) throw new Error()
      const data = await response.json()
      if (attempt !== epoch.current) return
      if (data.mode === 'local-development') {
        setState('development')
        return
      }
      if (typeof data.csrf !== 'string' || typeof data.username !== 'string'
          || !Number.isFinite(data.expires_in_seconds)) throw new Error()
      accept(data)
    } catch {
      if (attempt === epoch.current) {
        clear()
        setState('unavailable')
      }
    }
  }, [accept, clear])

  useEffect(() => {
    const expired = () => { clear(); setError('会话已失效，请重新登录。') }
    window.addEventListener(sessionExpired, expired)
    if (typeof BroadcastChannel === 'function') {
      const updates = new BroadcastChannel('guanheng-auth')
      updates.onmessage = () => { clear(); setError('当前浏览器的观衡会话已变更。') }
      channel.current = updates
    }
    void check()
    return () => {
      epoch.current++
      channel.current?.close()
      channel.current = null
      window.removeEventListener(sessionExpired, expired)
    }
  }, [check, clear])

  useEffect(() => {
    if (state !== 'sign-in') return
    let mounted = true
    void authRequest('setup').then(async response => {
      if (response.ok) {
        const result = await response.json()
        if (mounted) setConfigured(result.configured)
      }
    }).catch(() => {})
    return () => { mounted = false }
  }, [state])

  useEffect(() => {
    if (state !== 'ready' || !session) return
    const verify = () => { setCovered(true); void check() }
    const visibility = () => {
      if (document.visibilityState === 'hidden') {
        epoch.current++
        setCovered(true)
      } else verify()
    }
    const restore = (event: PageTransitionEvent) => { if (event.persisted) verify() }
    const activity = (event: Event) => {
      if (!event.isTrusted || document.visibilityState !== 'visible') return
      const now = Date.now()
      if (now - lastActivity.current < 60_000) return
      lastActivity.current = now
      const issued = epoch.current
      void consoleFetch('/v1/auth/activity', { method: 'POST', signal: AbortSignal.timeout(8000) })
        .then(async response => {
          if (response.ok) {
            const refreshed = await response.json()
            if (epoch.current === issued && session.csrf === refreshed.csrf) {
              expires.current = performance.now() + refreshed.expires_in_seconds * 1000
              setSession(refreshed)
            }
          }
        }).catch(() => {})
    }
    const expiry = window.setTimeout(verify, Math.max(500, expires.current - performance.now() + 1000))
    document.addEventListener('visibilitychange', visibility)
    window.addEventListener('pageshow', restore)
    document.addEventListener('pointerdown', activity)
    document.addEventListener('keydown', activity)
    return () => {
      window.clearTimeout(expiry)
      document.removeEventListener('visibilitychange', visibility)
      window.removeEventListener('pageshow', restore)
      document.removeEventListener('pointerdown', activity)
      document.removeEventListener('keydown', activity)
    }
  }, [state, session, check])

  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setBusy(true)
    setError('')
    const data = new FormData(event.currentTarget)
    const issued = ++epoch.current
    try {
      const challenge = await authRequest('challenge')
      if (!challenge.ok) throw new Error(await errorMessage(challenge))
      const proof = await challenge.json()
      setConfigured(proof.configured)
      const response = await authRequest('login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Guanheng-CSRF': proof.csrf },
        body: JSON.stringify({ username: data.get('username'), password: data.get('password') }),
      })
      if (!response.ok) throw new Error(await errorMessage(response))
      const signedIn = await response.json()
      if (issued === epoch.current) accept(signedIn)
    } catch (failure) {
      if (issued === epoch.current) setError(failure instanceof Error ? failure.message : '无法登录观衡。')
    } finally {
      setBusy(false)
    }
  }

  async function change(action: Change, event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault()
    setBusy(true)
    setError('')
    const data = event && Object.fromEntries(new FormData(event.currentTarget))
    try {
      const response = await consoleFetch('/v1/auth/' + action, {
        method: 'POST', signal: AbortSignal.timeout(8000),
        ...(data ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) } : {}),
      })
      if (!response.ok) throw new Error(await errorMessage(response))
      clear()
      channel.current?.postMessage('signed-out')
    } catch (failure) {
      if (action === 'logout') {
        clear()
        channel.current?.postMessage('signed-out')
        setError('此页面已退出。服务器未确认注销，请恢复连接后重新登录。')
      } else {
        setError(failure instanceof Error ? failure.message : '未能核对操作结果。')
      }
    } finally {
      setBusy(false)
    }
  }

  if (state === 'development') return children
  if (state === 'checking') return <main className="gh-login"><p role="status">正在核验登录状态…</p></main>
  if (state === 'unavailable') return <main className="gh-login"><section className="gh-login-card">
    <h1>无法连接观衡</h1><p>{window.location.origin}</p>
    <button type="button" onClick={() => { setState('checking'); void check() }}>重新连接</button>
  </section></main>
  if (state === 'sign-in') return <main className="gh-login">
    <form className="gh-login-card" onSubmit={login}>
      <h1>登录观衡</h1><p className="gh-login-origin">{window.location.origin}</p>
      {configured === false && <p>请先在服务器本机运行观衡启动器的 <code>set-login</code> 命令设置凭据。</p>}
      <label>用户名<input name="username" autoComplete="username" autoCapitalize="none" required maxLength={64} /></label>
      <label>密码<input name="password" type={visiblePassword ? 'text' : 'password'} autoComplete="current-password" required maxLength={256} /></label>
      <label className="gh-password-toggle"><input type="checkbox" checked={visiblePassword}
        onChange={event => setVisiblePassword(event.target.checked)} />显示密码</label>
      {error && <p role="alert">{error}</p>}
      <button type="submit" disabled={busy}>{busy ? '正在登录…' : '登录'}</button>
    </form>
  </main>
  return <>
    {covered && <main className="gh-login"><p role="status">正在核验登录状态…</p></main>}
    <div hidden={covered}>
    <div className="gh-session-bar">
      <button type="button" aria-expanded={settingsOpen} onClick={() => { setError(''); setSettingsOpen(!settingsOpen) }}>登录与安全 · {session?.username}</button>
      {settingsOpen && <section className="gh-session-settings" aria-label="登录与安全">
        <form onSubmit={event => void change('password', event)}>
          <label>当前密码<input type="password" name="current_password" autoComplete="current-password" required maxLength={256} /></label>
          <label>新密码<input type="password" name="new_password" autoComplete="new-password" required minLength={15} maxLength={256} /></label>
          <button type="submit" disabled={busy}>修改密码并退出全部设备</button>
        </form>
        <button type="button" disabled={busy} onClick={() => void change('logout')}>退出当前设备</button>
        <button type="button" disabled={busy} onClick={() => void change('logout-all')}>退出全部设备</button>
        {error && <p role="alert">{error}</p>}
      </section>}
    </div>
    {children}
    </div>
  </>
}
