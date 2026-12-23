import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { Settings, Activity, BarChart3, CandlestickChart, Circle, LayoutDashboard, Lightbulb, ReceiptText, ServerCog, UserRound } from 'lucide-react'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import brand from '../../config/project-branding.json'
import './observer-theme.css'
import { SecurityAutocomplete } from './SecurityAutocomplete'
import { ObserverThemeSwitch } from './ObserverTheme'
import { useWorkspaceAccess } from './workspaceAccess'
import { runLabel, type CurrentRun } from './currentRun'
import { absoluteChinaTime } from '../components/RelativeTime'

const destinations = [
  { id: 'dashboard', label: '总览', icon: LayoutDashboard },
  { id: 'market', label: '行情', icon: CandlestickChart },
  { id: 'observation', label: '市场观察', icon: Activity },
  { id: 'strategy-management', label: '策略管理', icon: Lightbulb },
  { id: 'strategies', label: '在线运行', icon: Activity },
  { id: 'backtests', label: '回测', icon: BarChart3 },
  { id: 'account', label: '账户', icon: UserRound },
  { id: 'orders', label: '交易记录', icon: ReceiptText },
  { id: 'operations', label: '系统状态', icon: ServerCog },
  { id: 'management', label: '系统管理', icon: Settings },
] as const

const navigationGroups = [
  { label: '总览与市场', items: destinations.slice(0, 3) },
  { label: '策略与账户', items: destinations.slice(3, 8) },
  { label: '运维', items: destinations.slice(8) },
]
const homepageKey = 'guanheng.workspace.homepage'

export function readWorkspaceHomepage() {
  try {
    const preferred = window.localStorage.getItem(homepageKey)
    if (destinations.some(({ id }) => preferred === `/${id}`)) return preferred!
  } catch { /* 浏览器存储不可用时使用总览。 */ }
  return '/dashboard'
}

function chinaDate(now: Date) {
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', weekday: 'long',
  }).format(now)
}

/** 统一只读工作区外壳；连接标识仅代表观衡接口，账户/行情状态由各页事实说明。 */
export function ObserverLayout({ children, connected, failed = false, currentRun: run }: {
  children: ReactNode; connected: boolean; failed?: boolean; currentRun?: CurrentRun | null
}) {
  const [today, setToday] = useState(() => new Date())
  const [homepage, setHomepage] = useState(readWorkspaceHomepage)
  const location = useLocation()
  const navigate = useNavigate()
  const { account, permissions, preferredStrategy } = useWorkspaceAccess()
  const strategy = new URLSearchParams(location.search).get('strategy') ?? preferredStrategy
  const accountLabel = account ? [account.environment === 'simulation' ? '仿真' : account.environment === 'live' ? '实盘' : '环境待核实', account.label].filter(Boolean).join(' · ')
    : permissions?.account.enabled === false ? '不可用' : '待核实'
  const permissionLabels = { account: '查询账户', watchlist: '管理自选', backtest: '运行回测', strategy: '控制策略' } as const
  const observation = location.pathname === '/observation' || location.pathname.startsWith('/observation/')
  // ObservationShell保留自己的主内容地标，其余独立页面由统一外壳提供main。
  const Content = observation ? 'div' : 'main'
  useEffect(() => {
    const timer = window.setInterval(() => setToday(new Date()), 60_000)
    return () => window.clearInterval(timer)
  }, [])
  return <div className={`app-shell independent-shell observer-design${observation ? ' observer-design-observation' : ''}${location.pathname === '/market' ? ' observer-design-market' : ''}`}>
    <a className="skip-link" href="#workspace-content">跳到主要内容</a>
    <aside className="sidebar" aria-label="工作区侧边栏">
      <NavLink className="brand-lockup" to="/dashboard" aria-label={brand.display_name}>
        <span className="observer-brand-emblem" aria-hidden="true"><BarChart3 size={18} strokeWidth={2.1} /></span>
        <span className="observer-brand-text"><strong>{brand.short_name}</strong><span>量化观察平台</span></span>
      </NavLink>
      <nav aria-label="主要工作区">{navigationGroups.map(group => <div key={group.label} className="observer-nav-group">
        <span className="observer-nav-label">{group.label}</span>
        {group.items.map(({ id, label, icon: Icon }) =>
        <NavLink key={id} to={`/${id}${strategy && (id === 'strategy-management' || id === 'strategies' || id === 'backtests') ? `?${new URLSearchParams({ strategy })}` : ''}`} className={({ isActive }) => isActive ? 'nav-item nav-item-active' : 'nav-item'}>
          <Icon size={18} strokeWidth={1.7} aria-hidden="true" /><span>{label}</span>
        </NavLink>)}
      </div>)}
      </nav>
      <div className="sidebar-footer"><BarChart3 size={15} aria-hidden="true" /><span>观衡 · 数据与策略观察</span></div>
    </aside>
    <header className="topbar">
      <SecurityAutocomplete initialSearch={location.pathname === '/market' ? new URLSearchParams(location.search).get('search') ?? '' : ''}
        onSelect={term => navigate(`/market?${new URLSearchParams({ search: term })}`)} />
      <div className="observer-header-meta">
        <span className={`observer-service-state${failed ? ' observer-service-warning' : ''}`} role="status" title="表示观衡接口的读取状态；具体账户和行情时间见对应页面。">
          <Circle size={8} fill="currentColor" aria-hidden="true" />{failed ? connected ? '刷新待重试' : '连接待恢复' : connected ? '观衡连接正常' : '正在连接'}
        </span>
        {permissions ? <>
          <NavLink className="observer-mode observer-context-label" to="/account"
            title={account ? absoluteChinaTime(account.observed_at) : permissions.account.reason ?? undefined}>查看账户 · {accountLabel}</NavLink>
          {permissions.strategy.managed !== false ? <NavLink className="observer-mode observer-context-label" to="/strategies"
            title={run?.observed_at ? absoluteChinaTime(run.observed_at) : undefined}>策略 · {runLabel(run)}</NavLink> : null}
          <details className="observer-access"><summary>权限</summary><div className="observer-access-panel">
            <ul>{(Object.keys(permissionLabels) as (keyof typeof permissionLabels)[]).map(name => <li key={name}>
              <strong>{permissionLabels[name]} · {permissions[name].enabled ? '可用' : '受限'}</strong>
              {permissions[name].reason ? <small>{permissions[name].reason}</small> : null}</li>)}</ul>
            {destinations.some(({ id }) => location.pathname === `/${id}`) ? <button type="button"
              disabled={homepage === location.pathname} onClick={() => {
                try { localStorage.setItem(homepageKey, location.pathname); setHomepage(location.pathname) }
                catch { /* 浏览器存储不可用时保留此前的首页。 */ }
              }}>{homepage === location.pathname ? '当前工作区已设为首页' : '设为首页'}</button> : null}
          </div></details>
        </> : <span className="observer-mode">只读</span>}
        <time dateTime={today.toISOString()}>{chinaDate(today)}</time>
        <ObserverThemeSwitch />
      </div>
    </header>
    <Content className="workspace-main" id="workspace-content" tabIndex={-1}>
      {children}
    </Content>
  </div>
}
