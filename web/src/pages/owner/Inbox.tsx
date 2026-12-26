import { useCallback, useEffect, useState } from 'react'
import { api } from '../../lib/api'
import { useOwnerEvents } from '../../lib/hooks'
import { formatNaira } from '../../lib/money'
import { Field, Notice, PinDialog, METHOD_LABEL, timeAgo } from '../../components/ui'
import type { PendingPayment } from '../../types'

export function Inbox() {
  const [items, setItems] = useState<PendingPayment[]>([])
  const [error, setError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState<PendingPayment | null>(null)
  const [voiding, setVoiding] = useState<PendingPayment | null>(null)
  const [note, setNote] = useState('')
  const [reason, setReason] = useState('')
  const [toShelf, setToShelf] = useState(false)

  const load = useCallback(() => {
    api.pendingPayments().then((r) => { setItems(r.payments); setError(null) }).catch((e: Error) => setError(e.message))
  }, [])
  useEffect(() => {
    load()
    const t = window.setInterval(load, 20_000)
    return () => window.clearInterval(t)
  }, [load])
  useOwnerEvents(true, load)

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">Waiting for you</h2>
      <p className="text-sm text-slate-600">Check your bank alert or POS alert, then confirm. Confirm only when the money is really in.</p>
      {error && <Notice kind="error">{error}</Notice>}
      {items.length === 0 && !error && <Notice kind="ok">Nothing waiting.</Notice>}
      {items.map((p) => (
        <div key={p.order_id} className="card space-y-2">
          <div className="flex items-start justify-between">
            <div>
              <div className="text-xl font-bold">{formatNaira(p.total_amount_kobo)}</div>
              <div className="text-sm text-slate-600">{METHOD_LABEL[p.payment_method]} · {p.order_source.replace(/_/g, ' ').toLowerCase()}</div>
            </div>
            <div className="text-right text-xs text-slate-500">{timeAgo(p.created_at)}<br />by {p.staff_name}</div>
          </div>
          <div className="text-sm">
            {p.offline_sender_name && <div>Sender: <b>{p.offline_sender_name}</b></div>}
            {p.payment_reference && <div>Receipt ref: <b>{p.payment_reference}</b></div>}
            {p.offline_transfer_session_id && <div>Session/ref: <b>{p.offline_transfer_session_id}</b></div>}
            {p.customer_name && <div>Customer: {p.customer_name}</div>}
            <div className="text-xs text-slate-500">{p.pack_codes.join(', ')}</div>
          </div>
          {p.status === 'UNVERIFIED_DISCREPANCY' && <Notice kind="error">No matching credit was found for this transfer.</Notice>}
          <div className="flex gap-2">
            <button className="btn-primary flex-1" onClick={() => { setNote(''); setConfirming(p) }}>Confirm paid</button>
            <button className="btn-secondary flex-1" onClick={() => { setReason(''); setToShelf(false); setVoiding(p) }}>Void</button>
          </div>
        </div>
      ))}

      {confirming && (
        <PinDialog
          title={`Confirm ${formatNaira(confirming.total_amount_kobo)} received`}
          confirmLabel="Confirm paid"
          extra={<Field label="Note (optional)"><input className="input" value={note} onChange={(e) => setNote(e.target.value)} /></Field>}
          onClose={() => setConfirming(null)}
          onSubmit={async (pin) => { await api.confirmPayment(confirming.order_id, pin, note); load() }}
        />
      )}
      {voiding && (
        <PinDialog
          title={`Void ${formatNaira(voiding.total_amount_kobo)} order`}
          confirmLabel="Void order"
          extra={
            <div className="space-y-3">
              <Field label="Reason"><input className="input" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
              <label className="flex items-start gap-2 text-sm">
                <input type="checkbox" className="mt-1" checked={toShelf} onChange={(e) => setToShelf(e.target.checked)} />
                <span>The food is still sealed in the shop: put the packs back on sale (otherwise they are marked spoiled).</span>
              </label>
            </div>
          }
          onClose={() => setVoiding(null)}
          onSubmit={async (pin) => {
            if (reason.trim().length < 3) throw new Error('Give a short reason')
            await api.voidOrder(voiding.order_id, pin, reason.trim(), toShelf)
            load()
          }}
        />
      )}
    </div>
  )
}
