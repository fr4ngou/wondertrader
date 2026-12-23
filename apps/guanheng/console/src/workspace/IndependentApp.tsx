import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { EmptyState } from '../components/EmptyState'
import { fetchReadJson } from '../api'
import './independent.css'
import './pro-surfaces.css'
import { ObserverLayout, readWorkspaceHomepage } from './ObserverLayout'
import { WorkspaceAccess, type Permissions, type ResearchParameters, useAccountContext } from './workspaceAccess'
import { useOperationsStatus } from './useOperationsStatus'

const MinuteWorkspace = lazy(() => import('./MinuteWorkspace'))
const AccountWorkspace = lazy(() => import('./AccountWorkspace'))
const StrategyWorkspace = lazy(() => import('./StrategyWorkspace'))
const StrategyLaunch = lazy(() => import('./StrategyLaunch'))
const NativeStrategyWorkspace = lazy(() => import('./NativeStrategyWorkspace'))
const BacktestWorkspace = lazy(() => import('./BacktestWorkspace'))
const ManagementWorkspace = lazy(() => import('./management/ManagementWorkspace'))
const OperationsWorkspace = lazy(() => import('./OperationsWorkspace'))
const ObservationShell = lazy(() => import('../observation/ObservationShell'))
const navigation = [
  ['dashboard', '总览'], ['market', '行情'], ['observation', '市场观察'],
  ['strategies', '策略'], ['account', '账户'], ['orders', '交易记录'], ['operations', '系统状态'],
] as const

export type Capabilities = { read_only: boolean; permissions?: Permissions; features: Record<string, {
  available: boolean; periods?: string[]; timeout_seconds?: number; reason: string | null; source?: 'qmt_proxy'
}> }

const unknownFeatures: Capabilities['features'] = {
  minute_chart: { available: false, periods: ['1m', '5m', '1d'], reason: '连接信息暂不可用，可直接查询行情。' },
  account: { available: false, reason: '连接信息暂不可用，可主动刷新账户。' },
}

async function readCapabilities(signal: AbortSignal): Promise<Capabilities> {
  const data = await fetchReadJson<Capabilities>('/v1/ui/capabilities', '应用能力', signal, 'status')
  if (data == null || typeof data !== 'object' || data.read_only !== true || typeof data.features?.minute_chart?.available !== 'boolean') {
    throw new Error('应用能力格式无效，当前保持只读')
  }
  if (data.permissions !== undefined && (!data.permissions || (['account', 'watchlist', 'backtest', 'strategy'] as const).some(name =>
    typeof data.permissions?.[name]?.enabled !== 'boolean'
    || (data.permissions[name].reason !== null && typeof data.permissions[name].reason !== 'string'))
    || (data.permissions.strategy.managed !== undefined && typeof data.permissions.strategy.managed !== 'boolean')
    || (data.permissions.account.direct !== undefined && typeof data.permissions.account.direct !== 'boolean'))) {
    throw new Error('权限信息格式无效，请重新读取')
  }
  return data
}

export default function IndependentApp() {
  const capability = useQuery({ queryKey: ['independent-capabilities'], queryFn: ({ signal }) => readCapabilities(signal), retry: false })
  const features = capability.data?.features ?? unknownFeatures
  const knownPermissions = capability.data?.permissions
  const permissions = knownPermissions && capability.isError ? {
    account: { ...knownPermissions.account, enabled: false, reason: '账户权限待核实' },
    watchlist: { enabled: false, reason: '自选权限待核实' },
    backtest: { enabled: false, reason: '回测权限待核实' },
    strategy: { ...knownPermissions.strategy, enabled: false, reason: '策略控制权限待核实' },
  } : knownPermissions
  const directAccount = permissions?.account.direct === true
  const accountContext = useAccountContext(directAccount && permissions?.account.enabled === true)
  const operations = useOperationsStatus(Boolean(permissions))
  const currentRun = operations.isError ? undefined : operations.data?.current_run
  const [preferredStrategy, setPreferredStrategy] = useState<string>()
  const [onlineResearch, setOnlineResearch] = useState<ResearchParameters>()
  const watchlistCapability = permissions?.watchlist.enabled === false && features.personal_watchlist
    ? { ...features.personal_watchlist, editable: false, reason: permissions.watchlist.reason }
    : features.personal_watchlist
  const context = { permissions, directAccount, ...accountContext, preferredStrategy, setPreferredStrategy, onlineResearch, setOnlineResearch }
  const location = useLocation()
  const navigate = useNavigate()
  const orderParams = new URLSearchParams(location.search)
  const { scope_id: scope, trading_day: day } = accountContext.account ?? {}
  const orderScopes = useRef(new Map<string, { scope: string; day?: string | null }>())
  const previousOrderScope = orderScopes.current.get(location.key)
  const staleOrderFilters = Boolean(scope && previousOrderScope && (previousOrderScope.scope !== scope
    || (previousOrderScope.day && day && previousOrderScope.day !== day)))
  if (staleOrderFilters) for (const key of ['status', 'run', 'symbol']) orderParams.delete(key)
  const orderSearch = orderParams.toString()
  useEffect(() => {
    if (location.pathname !== '/orders' || !scope) return
    if (staleOrderFilters && orderSearch !== new URLSearchParams(location.search).toString()) {
      navigate({ pathname: location.pathname, search: orderSearch }, { replace: true })
    } else {
      orderScopes.current.set(location.key, { scope, day: day ?? previousOrderScope?.day })
    }
  }, [scope, day, previousOrderScope?.day, staleOrderFilters, orderSearch, location.key, location.pathname, location.search, navigate])
  const title = navigation.find(([id]) => location.pathname.startsWith(`/${id}`))?.[1] ?? '工作区'
  if (location.pathname === '/observation' || location.pathname.startsWith('/observation/')) {
    return <WorkspaceAccess.Provider value={context}><ObserverLayout connected={Boolean(capability.data)} failed={capability.isError} currentRun={currentRun}>
      <Suspense fallback={<p role="status">正在加载市场观察…</p>}><ObservationShell embedded /></Suspense>
    </ObserverLayout></WorkspaceAccess.Provider>
  }
  return <WorkspaceAccess.Provider value={context}><ObserverLayout connected={Boolean(capability.data)} failed={capability.isError} currentRun={currentRun}>
      {capability.isError ? <section className="capability-alert-banner" role="alert"><div><h2>连接信息暂时无法更新</h2><p>{capability.error.message}</p>{capability.data ? <p>当前保留已读取的页面及连接信息，可继续查看数据和各自的查询时间。</p> : null}</div><button onClick={() => void capability.refetch()}>重新读取连接信息</button></section> : null}
      {capability.isPending ? <p role="status">正在读取连接信息…</p> : null}
      <Suspense fallback={<p role="status">正在加载工作区…</p>}><Routes>
            <Route path="/" element={<Navigate to={readWorkspaceHomepage()} replace />} />
            <Route path="/dashboard" element={<AccountWorkspace key={`overview:${accountContext.accountGeneration}`} view="overview" observationAvailable={features.market_observation?.available === true} capability={features.account ?? unknownFeatures.account} />} />
            <Route path="/market" element={<MinuteWorkspace capability={features.minute_chart} capabilityPending={capability.isPending} accountCapability={features.account} watchlistCapability={watchlistCapability} searchCapability={features.security_search} initialSearch={new URLSearchParams(location.search).get('search') ?? ''} />} />
            <Route path="/account" element={<AccountWorkspace key={`account:${accountContext.accountGeneration}`} capability={features.account ?? unknownFeatures.account} />} />
            <Route path="/orders" element={<>
              <AccountWorkspace key={`trading-records:${accountContext.accountGeneration}:${orderSearch}`} view="trading-records"
                initialOrderFilter={['working', 'partially_filled', 'cancel_pending', 'rejected'].includes(orderParams.get('status') ?? '') ? orderParams.get('status')! : ''}
                initialRunFilter={orderParams.get('run') ?? ''} initialSymbolFilter={orderParams.get('symbol') ?? ''}
                initialRecordKind={orderParams.get('type') === 'deal' ? 'deal' : 'order'}
                capability={features.account ?? unknownFeatures.account} />
              {features.native_wt_monitor?.available ? <NativeStrategyWorkspace tradesOnly /> : null}
            </>} />
            <Route path="/strategy-management" element={<StrategyLaunch mode="manage" />} />
            <Route path="/online" element={<Navigate replace to={'/strategies' + location.search + location.hash} state={location.state} />} />
            <Route path="/strategies" element={features.native_wt_monitor?.available && new URLSearchParams(location.search).get("tab") !== "backtests" ? <NativeStrategyWorkspace /> : <StrategyWorkspace />} />
            <Route path="/management" element={<ManagementWorkspace />} />
            <Route path="/operations" element={<OperationsWorkspace />} />
            <Route path="/portfolio" element={<StrategyTabRedirect tab="holdings" />} />
            <Route path="/backtests" element={<BacktestWorkspace />} />
            {['/research/*', '/news/*'].map(path => <Route path={path} element={<Navigate to="/market" replace />} key={path} />)}
            <Route path="/grafana/*" element={<Navigate to="/operations" replace />} />
            <Route path="/audit" element={<Navigate to="/operations" replace />} />
            <Route path="*" element={<section className="workspace-page"><h1>{title}</h1><EmptyState title="该功能尚未接通" detail="当前版本尚未接通此功能，可先使用行情页查看已接入的分钟数据。" /></section>} />
          </Routes></Suspense>
  </ObserverLayout></WorkspaceAccess.Provider>
}

function StrategyTabRedirect({ tab }: { tab: string }) {
  const { search } = useLocation()
  const params = new URLSearchParams(search)
  params.set('tab', tab)
  return <Navigate to={`/strategies?${params}`} replace />
}
