import { useLiveQuery } from 'dexie-react-hooks'
import { useState } from 'react'
import { api } from '../../lib/api'
import { db, delMeta } from '../../lib/db'
import { formatNaira, nairaToKobo } from '../../lib/money'
import { useSession } from '../../lib/session'
import { syncNow } from '../../lib/sync'
import { Field, Notice } from '../../components/ui'
import type { BlindCloseResult } from '../../types'

export function Close() {
  const { user, logout } = useSession()
  const staffId = user!.id
  const waiting = useLiveQuery(() => db.queue.where('staffId').equals(staffId).filter((o) => o.status === 'queued').count(), [staffId], 0)
  const problems = useLiveQuery(() => db.queue.where('staffId').equals(staffId).filter((o) => o.status === 'rejected').count(), [staffId], 0)
  const [cash, setCash] = useState('')
  const [packs, setPacks] = useState('')
  const [notes, setNotes] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<BlindCloseResult | null>(null)

  async function close() {
    const kobo = nairaToKobo(cash)
    const count = /^\d+$/.test(packs) ? Number(packs) : null
    if (kobo === null || count === null) return setError('Type the cash in the till and the number of packs left.')
    if (!window.confirm('Close the shift? You will be signed out.')) return
    setBusy(true)
    setError(null)
    try {
      setResult(await api.blindClose(kobo, count, notes.trim()))
      await delMeta('shift')
      await delMeta(`cart:${staffId}`)
      await db.packs.clear()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not close the shift')
    } finally {
      setBusy(false)
    }
  }

  if (result) {
    const row = (label: string, value: string, bad = false) => (
      <div className="flex justify-between py-1.5"><span>{label}</span><b className={bad ? 'text-red-700' : ''}>{value}</b></div>
    )
    return (
      <div className="space-y-4">
        <Notice kind={result.has_cash_variance || result.has_pack_variance ? 'warn' : 'ok'}>Shift closed. The owner has been notified of any difference.</Notice>
        <div className="card divide-y divide-slate-100 text-sm">
          {row('Cash you counted', formatNaira(result.physical_cash_kobo))}
          {row('Cash expected', formatNaira(result.expected_cash_kobo))}
          {row('Cash difference', formatNaira(result.cash_variance_kobo), result.has_cash_variance)}
          {row('Packs you counted', String(result.physical_pack_count))}
          {row('Packs expected', String(result.expected_pack_count))}
          {row('Pack difference', String(result.pack_variance), result.has_pack_variance)}
          {row('Transfers/cards waiting for the owner', formatNaira(result.pending_offline_transfer_total_kobo))}
        </div>
        <button className="btn-primary w-full" onClick={() => void logout()}>Done</button>
      </div>
    )
  }

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">Close shift</h2>
      <Notice kind="info">Count the cash and the packs first. You will only see the system's numbers after you submit yours.</Notice>
      {waiting > 0 && (
        <Notice kind="warn">
          {waiting} sale(s) are not sent yet. Send them before closing, or they will be recorded after the shift ends.
          <button className="btn-secondary ml-2 !py-1" onClick={() => void syncNow(staffId)}>Send now</button>
        </Notice>
      )}
      {problems > 0 && <Notice kind="error">{problems} sale(s) have a problem. Open the Queue and tell the owner.</Notice>}
      {error && <Notice kind="error">{error}</Notice>}
      <div className="card space-y-3">
        <Field label="Cash in the till (₦)"><input className="input" inputMode="decimal" value={cash} onChange={(e) => setCash(e.target.value)} /></Field>
        <Field label="Unsold packs on the shelf" hint="Count the labelled packs still in the shop"><input className="input" inputMode="numeric" value={packs} onChange={(e) => setPacks(e.target.value.replace(/\D/g, ''))} /></Field>
        <Field label="Notes (optional)"><input className="input" value={notes} onChange={(e) => setNotes(e.target.value)} /></Field>
        <button className="btn-danger w-full" onClick={() => void close()} disabled={busy || waiting > 0}>{busy ? 'Closing…' : 'Close shift'}</button>
        {waiting > 0 && <p className="text-xs text-slate-500">Closing is blocked until every sale is sent.</p>}
      </div>
    </div>
  )
}
