import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ApiError, NetworkError, api } from '../../lib/api'
import { getMeta, setMeta } from '../../lib/db'
import { formatNaira } from '../../lib/money'
import { refreshCatalog, refreshSources } from '../../lib/sync'
import { Notice } from '../../components/ui'
import type { ShiftCurrent } from '../../types'

export function StaffHome() {
  const [shift, setShift] = useState<ShiftCurrent | null | undefined>(undefined) // undefined = loading
  const [offlineNote, setOfflineNote] = useState(false)
  const [startFloat, setStartFloat] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const s = await api.currentShift()
      await setMeta('shift', s)
      setShift(s)
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        await setMeta('shift', null)
        setShift(null)
        api.openingFloat().then((r) => setStartFloat(r.opening_float_kobo)).catch(() => undefined)
      } else if (e instanceof NetworkError) {
        setOfflineNote(true)
        setShift((await getMeta<ShiftCurrent | null>('shift')) ?? null)
      } else {
        setError(e instanceof Error ? e.message : 'Could not load the shift')
      }
    }
  }, [])
  useEffect(() => void load(), [load])

  async function open() {
    setBusy(true)
    setError(null)
    try {
      await api.openShift()
      await load()
      refreshCatalog().catch(() => undefined)
      refreshSources().catch(() => undefined)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not open the shift')
    } finally {
      setBusy(false)
    }
  }

  if (shift === undefined) return <p className="text-slate-500">Loading…</p>

  return (
    <div className="space-y-4">
      {offlineNote && <Notice kind="warn">Offline: showing the last known shift. You can keep selling.</Notice>}
      {error && <Notice kind="error">{error}</Notice>}
      {shift ? (
        <div className="card space-y-3">
          <div className="text-sm text-slate-500">Shift open since {new Date(shift.opened_at).toLocaleString()}</div>
          <div className="text-sm">Opening cash: <b>{formatNaira(shift.opening_cash_kobo)}</b></div>
          <div className="flex gap-2">
            <Link to="/sell" className="btn-primary flex-1">Start selling</Link>
            <Link to="/close" className="btn-secondary flex-1">Close shift</Link>
          </div>
        </div>
      ) : (
        <div className="card space-y-3">
          <h2 className="text-lg font-semibold">Open your shift</h2>
          <p className="text-sm text-slate-600">The till should start with the owner's float. Count it before you begin; if it is not right, tell the owner.</p>
          <div className="rounded-lg bg-slate-100 px-3 py-3 text-center">
            <div className="text-xs text-slate-500">Opening cash (set by the owner)</div>
            <div className="text-2xl font-bold">{startFloat === null ? '…' : formatNaira(startFloat)}</div>
          </div>
          <button className="btn-primary w-full" onClick={() => void open()} disabled={busy || offlineNote}>
            {busy ? 'Opening…' : 'Open shift'}
          </button>
          {offlineNote && <p className="text-xs text-amber-700">Opening a shift needs the internet.</p>}
        </div>
      )}
    </div>
  )
}
