import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ApiError, NetworkError, api } from '../../lib/api'
import { getMeta, setMeta } from '../../lib/db'
import { formatNaira, nairaToKobo } from '../../lib/money'
import { refreshCatalog, refreshSources } from '../../lib/sync'
import { Field, Notice } from '../../components/ui'
import type { ShiftCurrent } from '../../types'

export function StaffHome() {
  const [shift, setShift] = useState<ShiftCurrent | null | undefined>(undefined) // undefined = loading
  const [offlineNote, setOfflineNote] = useState(false)
  const [cash, setCash] = useState('')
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
    const kobo = nairaToKobo(cash || '0')
    if (kobo === null) return setError('Type the opening cash as a number, e.g. 5000')
    setBusy(true)
    setError(null)
    try {
      await api.openShift(kobo)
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
          <p className="text-sm text-slate-600">Count the cash in the till and type it below.</p>
          <Field label="Opening cash (₦)">
            <input className="input" inputMode="decimal" placeholder="0" value={cash} onChange={(e) => setCash(e.target.value)} />
          </Field>
          <button className="btn-primary w-full" onClick={() => void open()} disabled={busy || offlineNote}>
            {busy ? 'Opening…' : 'Open shift'}
          </button>
          {offlineNote && <p className="text-xs text-amber-700">Opening a shift needs the internet.</p>}
        </div>
      )}
    </div>
  )
}
