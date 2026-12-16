import { createContext } from 'react'

export type SessionChange = 'password' | 'logout' | 'logout-all'

export type SessionControls = {
  username: string
  managementAvailable: boolean
  busy: boolean
  error: string
  change: (action: SessionChange, data?: FormData) => Promise<void>
}

export const SessionControlsContext = createContext<SessionControls | null>(null)
