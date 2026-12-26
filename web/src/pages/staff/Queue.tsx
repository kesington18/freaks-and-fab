import { useLiveQuery } from 'dexie-react-hooks'
import { useEffect, useState } from 'react'
import { db } from '../../lib/db'
import { formatNaira } from '../../lib/money'
import { useSession } from '../../lib/session'
import { dismissRejected, syncNow } from '../../lib/sync'
import { Notice, METHOD_LABEL, timeAgo } from '../../components/ui'

export function Queue() {
  const { user } = useSession()
  const staffId = user!.id
  const rows = useLiveQuery(() => db.queue.where('staffId').equals(staffId).reverse().limit(60).toArray(), [staffId], [])
  const others = useLiveQuery(() => db.queue.filter((o) => o.staffId !== staffId && o.status === 'queued').count(), [staffId], 0)
  const [busy, setBusy] = useState(false)
  const [protectedStorage, setProtectedStorage] = useState<boolean | null>(null)
  const [msg, setMsg] = useState<string | null>(null)

  useEffect(() => {
    void navigator.storage?.persisted?.().then(setProtectedStorage)
  }, [])

  async function send() {
    setBusy(true)
    const r = await syncNow(staffId)
    setBusy(false)
    setMsg(r.offline ? 'Still offline. Sales stay safe on this tablet.' : r.unauthorized ? 'Session expired. Sign in again to send.' : r.error ?? `Sent ${r.synced}, rejected ${r.rejected}.`)
  }

  const waiting = rows.filter((r) => r.status === 'queued').length
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold">Sales on this tablet</h2>
        <button className="btn-primary" onClick={() => void send()} disabled={busy || waiting === 0}>{busy ? 'Sending…' : 'Send now'}</button>
      </div>
      {msg && <Notice kind="info">{msg}</Notice>}
      {others > 0 && <Notice kind="warn">{others} sale(s) from another cashier are waiting. They must sign in on this tablet to send them.</Notice>}
      {protectedStorage === false && <Notice kind="warn">This browser may delete saved sales if storage runs low. Install the app to the home screen and do not clear browser data.</Notice>}
      {rows.length === 0 && <p className="text-sm text-slate-500">No sales yet.</p>}
      <ul className="space-y-2">
        {rows.map((o) => (
          <li key={o.id} className="card text-sm">
            <div className="flex items-center justify-between">
              <b>{formatNaira(o.payload.total_amount_kobo)} · {METHOD_LABEL[o.payload.payment_method]}</b>
              <span className={o.status === 'synced' ? 'text-emerald-700' : o.status === 'rejected' ? 'text-red-700' : 'text-amber-700'}>
                {o.status === 'synced' ? 'Sent' : o.status === 'rejected' ? 'Problem' : 'Waiting'}
              </span>
            </div>
            <div className="text-xs text-slate-500">{timeAgo(o.createdAt)} · {o.payload.items.map((i) => i.pack_code).join(', ')}</div>
            {o.status === 'queued' && o.lastError && <div className="mt-1 text-xs text-slate-500">Last try: {o.lastError}</div>}
            {o.status === 'rejected' && (
              <div className="mt-2 space-y-2">
                <Notice kind="error">{o.lastError}. Tell the owner now: the food may already be out.</Notice>
                <button className="btn-secondary !py-1.5" onClick={() => window.confirm('Dismiss this? Make sure the owner knows.') && void dismissRejected(o.id!)}>Dismiss</button>
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  )
}
