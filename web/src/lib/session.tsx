import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { NetworkError, UNAUTHORIZED_EVENT, api } from './api'
import { db, delMeta, getMeta, setMeta } from './db'
import type { User } from '../types'

interface SessionValue {
  user: User | null
  loading: boolean
  login: (username: string, pin: string) => Promise<void>
  logout: () => Promise<void>
}

const SessionContext = createContext<SessionValue | null>(null)

export function SessionProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let alive = true
    void (async () => {
      try {
        const me = await api.me()
        const u: User = { id: me.user_id, username: me.username, fullName: me.full_name, role: me.role }
        await setMeta('user', u)
        if (alive) setUser(u)
      } catch (e) {
        if (e instanceof NetworkError) {
          // Offline at start-up: keep working with the last signed-in person; the cookie is checked when sync runs.
          const cached = await getMeta<User>('user')
          if (alive) setUser(cached ?? null)
        } else {
          await delMeta('user')
          if (alive) setUser(null)
        }
      } finally {
        if (alive) setLoading(false)
      }
    })()
    return () => {
      alive = false
    }
  }, [])

  useEffect(() => {
    const onExpired = () => setUser(null) // queued sales stay on the device
    window.addEventListener(UNAUTHORIZED_EVENT, onExpired)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onExpired)
  }, [])

  const login = useCallback(async (username: string, pin: string) => {
    const r = await api.login(username.trim().toLowerCase(), pin)
    const u: User = { id: r.user_id, username: r.username, fullName: r.full_name, role: r.role }
    await setMeta('user', u)
    setUser(u)
  }, [])

  const logout = useCallback(async () => {
    try {
      await api.logout()
    } catch {
      /* already expired or offline: the local sign-out below is what matters */
    }
    await delMeta('user')
    await delMeta('shift')
    await db.packs.clear()
    setUser(null)
  }, [])

  const value = useMemo(() => ({ user, loading, login, logout }), [user, loading, login, logout])
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>
}

export function useSession(): SessionValue {
  const ctx = useContext(SessionContext)
  if (!ctx) throw new Error('useSession outside SessionProvider')
  return ctx
}
