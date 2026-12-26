import { useLiveQuery } from 'dexie-react-hooks'
import { useCallback, useEffect, useState } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import { api } from '../lib/api'
import { useCatalogRefresh, useOnline, useOwnerEvents, useSyncWorker } from '../lib/hooks'
import { useSession } from '../lib/session'
import { pendingCount } from '../lib/sync'

const STAFF_NAV = [
  { to: '/', label: 'Shift', end: true },
  { to: '/sell', label: 'Sell' },
  { to: '/queue', label: 'Queue' },
  { to: '/close', label: 'Close' },
]
const OWNER_NAV = [
  { to: '/', label: 'Today', end: true },
  { to: '/inbox', label: 'Inbox' },
  { to: '/orders', label: 'Orders' },
  { to: '/packs', label: 'Packs' },
  { to: '/setup', label: 'Setup' },
]

export function Layout() {
  const { user, logout } = useSession()
  const online = useOnline()
  const isOwner = user?.role === 'OWNER'
  useSyncWorker(user)
  useCatalogRefresh(user)

  const queued = useLiveQuery(() => (user && !isOwner ? pendingCount(user.id) : 0), [user?.id], 0)
  const [inbox, setInbox] = useState(0)
  const loadInbox = useCallback(() => {
    if (isOwner && navigator.onLine) api.pendingPayments().then((r) => setInbox(r.count)).catch(() => undefined)
  }, [isOwner])
  useEffect(() => {
    loadInbox()
    const t = window.setInterval(loadInbox, 30_000)
    return () => window.clearInterval(t)
  }, [loadInbox])
  useOwnerEvents(isOwner, loadInbox)

  const nav = isOwner ? OWNER_NAV : STAFF_NAV
  const badge = (label: string) => (label === 'Queue' && queued ? queued : label === 'Inbox' && inbox ? inbox : 0)

  return (
    <div className="mx-auto flex min-h-screen max-w-3xl flex-col pb-20">
      <header className="sticky top-0 z-40 flex items-center justify-between bg-emerald-800 px-4 py-3 text-white">
        <div>
          <div className="text-base font-bold leading-tight">Freaks &amp; Fab</div>
          <div className="text-xs text-emerald-100">{user?.fullName}</div>
        </div>
        <div className="flex items-center gap-3 text-xs">
          <span className={`rounded-full px-2 py-1 font-semibold ${online ? 'bg-emerald-600' : 'bg-amber-500 text-slate-900'}`}>{online ? 'Online' : 'Offline'}</span>
          <button className="underline" onClick={() => void logout()}>
            Sign out
          </button>
        </div>
      </header>
      <main className="flex-1 space-y-4 p-4">
        <Outlet />
      </main>
      <nav className="fixed inset-x-0 bottom-0 z-40 border-t border-slate-200 bg-white">
        <div className="mx-auto flex max-w-3xl">
          {nav.map((n) => (
            <NavLink
              key={n.to}
              to={n.to}
              end={n.end}
              className={({ isActive }) => `relative flex-1 py-3 text-center text-sm font-semibold ${isActive ? 'text-emerald-800' : 'text-slate-500'}`}
            >
              {n.label}
              {badge(n.label) > 0 && <span className="ml-1 rounded-full bg-red-600 px-1.5 py-0.5 text-xs text-white">{badge(n.label)}</span>}
            </NavLink>
          ))}
        </div>
      </nav>
    </div>
  )
}
