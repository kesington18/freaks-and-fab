import { useEffect, useState } from 'react'
import { api } from '../../lib/api'
import { formatNaira } from '../../lib/money'
import { Notice, METHOD_LABEL, timeAgo } from '../../components/ui'
import type { OrderSource, RecentOrder } from '../../types'

const STATUSES = ['COMPLETED', 'PENDING_PAYMENT', 'PENDING_SYNC_VERIFICATION', 'UNVERIFIED_DISCREPANCY', 'VOIDED']

export function Orders() {
  const [rows, setRows] = useState<RecentOrder[]>([])
  const [sources, setSources] = useState<OrderSource[]>([])
  const [source, setSource] = useState('')
  const [status, setStatus] = useState('')
  const [error, setError] = useState<string | null>(null)

  useEffect(() => void api.sourcesAll().then(setSources).catch(() => undefined), [])
  useEffect(() => {
    api.recentOrders(source || undefined, status || undefined).then((r) => { setRows(r); setError(null) }).catch((e: Error) => setError(e.message))
  }, [source, status])

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">Orders</h2>
      <div className="grid grid-cols-2 gap-2">
        <select className="input" value={source} onChange={(e) => setSource(e.target.value)}>
          <option value="">All sources</option>
          {sources.map((s) => <option key={s.code} value={s.code}>{s.name}</option>)}
        </select>
        <select className="input" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">All statuses</option>
          {STATUSES.map((s) => <option key={s} value={s}>{s.replace(/_/g, ' ').toLowerCase()}</option>)}
        </select>
      </div>
      {error && <Notice kind="error">{error}</Notice>}
      <ul className="space-y-2">
        {rows.map((o) => (
          <li key={o.order_id} className="card text-sm">
            <div className="flex justify-between"><b>{formatNaira(o.total_amount_kobo)} · {METHOD_LABEL[o.payment_method]}</b><span className="text-xs text-slate-500">{timeAgo(o.created_at)}</span></div>
            <div className="text-slate-600">{o.order_source.replace(/_/g, ' ').toLowerCase()} · {o.staff_name} · {o.status.replace(/_/g, ' ').toLowerCase()}</div>
            {(o.customer_name || o.customer_phone) && <div className="text-xs text-slate-500">{[o.customer_name, o.customer_phone].filter(Boolean).join(' · ')}</div>}
            {(o.offline_sender_name || o.payment_reference || o.external_order_ref) && <div className="text-xs text-slate-500">{[o.offline_sender_name, o.payment_reference, o.external_order_ref].filter(Boolean).join(' · ')}</div>}
          </li>
        ))}
        {rows.length === 0 && !error && <p className="text-sm text-slate-500">No orders match.</p>}
      </ul>
    </div>
  )
}
