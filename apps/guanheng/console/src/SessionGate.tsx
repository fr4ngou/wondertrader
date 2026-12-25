import { type FormEvent, type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { consoleFetch, sessionExpired, setSessionProof } from './sessionApi'
import { SessionControlsContext, type SessionChange } from './sessionControls'
import './session.css'

type Session = { username: string; csrf: string; expires_in_seconds: number; management_available?: boolean }
type State = 'checking' | 'unavailable' | 'sign-in' | 'ready' | 'development'

const rememberKey = 'guanheng.remember-password'
const MAX_EXPIRY_TIMER_MS = 24 * 60 * 60 * 1000

function prefersPassword() {
  try { return localStorage.getItem(rememberKey) === '1' } catch { return false }
}

function passwordManager() {
  const { PasswordCredential } = window as Window & {
    PasswordCredential?: new (data: { id: string; password: string }) => Credential
  }
  return typeof navigator.credentials?.store === 'function' ? PasswordCredential : undefined
}

async function rememberPassword(data: FormData) {
  const PasswordCredential = passwordManager()
  if (PasswordCredential) {
    await navigator.credentials.store(new PasswordCredential({
      id: String(data.get('username')), password: String(data.get('password')),
    }))
  }
}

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
  const [settingsError, setSettingsError] = useState('')
  const [busy, setBusy] = useState(false)
  const [visiblePassword, setVisiblePassword] = useState(false)
  const [remember, setRemember] = useState(prefersPassword)
  const [passwordNotice, setPasswordNotice] = useState('')
  const loginForm = useRef<HTMLFormElement>(null)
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
    setSettingsError('')
    setVisiblePassword(false)
    setPasswordNotice('')
    setRemember(prefersPassword())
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
    let expiry = 0
    const scheduleExpiry = () => {
      const remaining = expires.current - performance.now() + 1000
      if (remaining > MAX_EXPIRY_TIMER_MS) {
        expiry = window.setTimeout(() => {
          if (performance.now() >= expires.current) verify()
          else scheduleExpiry()
        }, MAX_EXPIRY_TIMER_MS)
      } else {
        expiry = window.setTimeout(verify, Math.max(500, remaining))
      }
    }
    scheduleExpiry()
    document.addEventListener('visibilitychange', visibility)
    window.addEventListener('pageshow', restore)
    window.addEventListener('guanheng-native-resume', verify)
    document.addEventListener('pointerdown', activity)
    document.addEventListener('keydown', activity)
    return () => {
      window.clearTimeout(expiry)
      document.removeEventListener('visibilitychange', visibility)
      window.removeEventListener('pageshow', restore)
      window.removeEventListener('guanheng-native-resume', verify)
      document.removeEventListener('pointerdown', activity)
      document.removeEventListener('keydown', activity)
    }
  }, [state, session, check])

  function persistChoice(enabled: boolean) {
    // 本地只记录选择，账号和密码始终由浏览器管理。
    try {
      if (enabled) localStorage.setItem(rememberKey, '1')
      else localStorage.removeItem(rememberKey)
    } catch {
      setPasswordNotice('浏览器未保存偏好。')
    }
  }

  const fillRequest = useRef<AbortController | null>(null)
  const fillPassword = useCallback(async (mediation: 'optional' | 'required') => {
    const form = loginForm.current
    if (!form || !passwordManager() || typeof navigator.credentials.get !== 'function') return
    const user = form.elements.namedItem('username') as HTMLInputElement
    const password = form.elements.namedItem('password') as HTMLInputElement
    if (user.value || password.value || password.type !== 'password') return
    fillRequest.current?.abort()
    const request = new AbortController()
    fillRequest.current = request
    setPasswordNotice('')
    try {
      const options = { password: true, mediation, signal: request.signal }
      const saved = await navigator.credentials.get(options)
      if (request.signal.aborted || user.value || password.value || password.type !== 'password') return
      if (saved?.type === 'password' && 'password' in saved && typeof saved.password === 'string') {
        user.value = saved.id
        password.value = saved.password
        return
      }
    } catch {
      if (request.signal.aborted) return
    }
    setPasswordNotice(mediation === 'optional' ? '未填充密码' : '请手动输入密码')
  }, [])

  useEffect(() => {
    if (state !== 'sign-in' || !remember || !prefersPassword()) return
    void fillPassword('optional')
    return () => fillRequest.current?.abort()
  }, [state, remember, fillPassword])

  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    fillRequest.current?.abort()
    setBusy(true)
    setError('')
    setPasswordNotice('')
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
      if (issued !== epoch.current) return
      accept(signedIn)
      // 浏览器独立处理保存授权，用户取消保存时保留已建立的会话。
      if (data.has('remember')) {
        persistChoice(true)
        void rememberPassword(data).catch(() => {
          if (issued === epoch.current) setPasswordNotice('已登录。浏览器未能保存密码，请检查密码管理器设置或手动保存。')
        })
      }
    } catch (failure) {
      if (issued === epoch.current) setError(failure instanceof Error ? failure.message : '无法登录观衡。')
    } finally {
      setBusy(false)
    }
  }

  async function change(action: SessionChange, fields?: FormData) {
    setBusy(true)
    setSettingsError('')
    try {
      const response = await consoleFetch('/v1/auth/' + action, {
        method: 'POST', signal: AbortSignal.timeout(8000),
        ...(fields ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.fromEntries(fields)) } : {}),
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
        setSettingsError(failure instanceof Error ? failure.message : '未能核对操作结果。')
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
    <form ref={loginForm} className="gh-login-card" onSubmit={login}
      onInput={() => { fillRequest.current?.abort(); setPasswordNotice('') }}>
      <h1>登录观衡</h1><p className="gh-login-origin">{window.location.origin}</p>
      {configured === false && <p>请先在服务器本机运行观衡启动器的 <code>set-login</code> 命令设置凭据。</p>}
      <label>用户名<input name="username" autoComplete="username" autoCapitalize="none" required maxLength={64} /></label>
      <label>密码<input name="password" type={visiblePassword ? 'text' : 'password'} autoComplete="current-password" required maxLength={256} /></label>
      <div className="gh-login-options">
        <label className="gh-password-toggle"><input type="checkbox" checked={visiblePassword}
          onChange={event => setVisiblePassword(event.target.checked)} />显示密码</label>
        {passwordManager() && <label className="gh-password-toggle">
          <input type="checkbox" name="remember" disabled={busy} checked={remember}
            onChange={event => {
              setRemember(event.target.checked)
              setPasswordNotice('')
              if (!event.target.checked) persistChoice(false)
            }} />记住密码
        </label>}
      </div>
      {passwordNotice && <div className="gh-fill-hint" role="status">
        <span>{passwordNotice}</span>
        {remember && !visiblePassword && <button type="button" disabled={busy}
          onClick={() => void fillPassword('required')}>选择账号</button>}
      </div>}
      {error && <p role="alert">{error}</p>}
      <button type="submit" disabled={busy}>{busy ? '正在登录…' : '登录'}</button>
    </form>
  </main>
  return <>
    {covered && <main className="gh-login"><p role="status">正在核验登录状态…</p></main>}
    <div hidden={covered}>
      {passwordNotice && <div className="gh-password-notice" role="status">
        {passwordNotice}<button type="button" onClick={() => setPasswordNotice('')}>关闭提示</button>
      </div>}
      <SessionControlsContext.Provider value={session ? {
        username: session.username, managementAvailable: session.management_available !== false,
        busy, error: settingsError, change,
      } : null}>
        {children}
      </SessionControlsContext.Provider>
    </div>
  </>
}
