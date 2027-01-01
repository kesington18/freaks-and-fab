import { useEffect, useRef } from 'react'
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { Layout } from './components/Layout'
import { useSession } from './lib/session'
import { Login } from './pages/Login'
import { Inbox } from './pages/owner/Inbox'
import { Orders } from './pages/owner/Orders'
import { Packs } from './pages/owner/Packs'
import { Setup } from './pages/owner/Setup'
import { Today } from './pages/owner/Today'
import { Close } from './pages/staff/Close'
import { StaffHome } from './pages/staff/Home'
import { Queue } from './pages/staff/Queue'
import { Sell } from './pages/staff/Sell'

export function App() {
  const { user, loading } = useSession()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const landed = useRef(false)
  useEffect(() => {
    // Opening the app always starts on the dashboard (Today for the owner, Shift for the cashier).
    if (loading || landed.current) return
    landed.current = true
    if (pathname !== '/') navigate('/', { replace: true })
  }, [loading, pathname, navigate])
  if (loading) return <p className="p-6 text-slate-500">Loading…</p>
  if (!user) return <Login />
  return (
    <Routes>
      <Route element={<Layout />}>
        {user.role === 'OWNER' ? (
          <>
            <Route index element={<Today />} />
            <Route path="inbox" element={<Inbox />} />
            <Route path="orders" element={<Orders />} />
            <Route path="packs" element={<Packs />} />
            <Route path="setup" element={<Setup />} />
          </>
        ) : (
          <>
            <Route index element={<StaffHome />} />
            <Route path="sell" element={<Sell />} />
            <Route path="queue" element={<Queue />} />
            <Route path="close" element={<Close />} />
          </>
        )}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}
