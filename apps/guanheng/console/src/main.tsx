import { lazy, StrictMode, Suspense } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { ConsoleBrowserRouter } from './components/ConsoleBrowserRouter'
import SessionGate from './SessionGate'
import './styles.css'
import { ObserverThemeProvider } from './workspace/ObserverTheme'
import { applyObserverTheme, readObserverTheme } from './workspace/observerAppearance'

applyObserverTheme(readObserverTheme())
const App = lazy(() => import('./workspace/IndependentApp'))

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: true,
      refetchOnReconnect: true,
    },
  },
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <ConsoleBrowserRouter>
        <ObserverThemeProvider>
          <SessionGate><Suspense fallback={<p role="status">正在加载观衡…</p>}><App /></Suspense></SessionGate>
        </ObserverThemeProvider>
      </ConsoleBrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
)
