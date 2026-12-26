import { useCallback, useEffect, useState } from 'react'
import { api } from '../../lib/api'
import { useOwnerEvents, type LiveEvent } from '../../lib/hooks'
import { formatNaira } from '../../lib/money'
import { Notice, METHOD_LABEL } from '../../components/ui'
import type { Summary } from '../../types'

function describe(e: LiveEvent): string {
  const d = e.data as Record<string, string | number | boolean | null>
  switch (e.kind) {
    case 'order_created':
      return `${d.staff_name}: ${formatNaira(Number(d.total_amount_kobo))} ${METHOD_LABEL[String(d.payment_method)] ?? d.payment_method} (${String(d.order_source).replace(/_/g, ' ').toLowerCase()})${String(d.status).startsWith('PENDING') ? ' · waiting for you' : ''}`
    case 'order_updated':
      return `An order is now ${String(d.status).replace(/_/g, ' ').toLowerCase()}`
    case 'order_voided':
      return `An order was voided${d.returned_to_shelf ? ' (packs back on shelf)' : ''}`
    case 'pack_spoiled':
      return `Pack ${d.code} marked spoiled by ${d.by}`
    case 'order_source_added':
      return `New delivery app added: ${d.name} (by ${d.added_by})`
    default:
      return e.kind
  }
}

function Breakdown({ title, data }: { title: string; data: Record<string, number> }) {
  const rows = Object.entries(data).sort((a, b) => b[1] - a[1])
  return (
    <div className="card">
      <h3 className="mb-2 text-sm font-semibold text-slate-600">{title}</h3>
      {rows.length === 0 ? <p className="text-sm text-slate-400">No sales yet</p> : rows.map(([k, v]) => (
        <div key={k} className="flex justify-between py-0.5 text-sm"><span>{METHOD_LABEL[k] ?? k.replace(/_/g, ' ')}</span><b>{formatNaira(v)}</b></div>
      ))}
    </div>
  )
}

export function Today() {
  const [summary, setSummary] = useState<Summary | null>(null)
  const [feed, setFeed] = useState<{ at: string; text: string }[]>([])
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    api.summary().then((s) => { setSummary(s); setError(null) }).catch((e: Error) => setError(e.message))
  }, [])
  useEffect(() => {
    load()
    const t = window.setInterval(load, 30_000)
    return () => window.clearInterval(t)
  }, [load])
  useOwnerEvents(true, (e) => {
    setFeed((f) => [{ at: e.at, text: describe(e) }, ...f].slice(0, 30))
    load()
  })

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">Today</h2>
      {error && <Notice kind="error">{error}</Notice>}
      {summary && (
        <>
          <div className="grid grid-cols-2 gap-3">
            <div className="card"><div className="text-xs text-slate-500">Sales</div><div className="text-xl font-bold">{formatNaira(summary.completed_total_kobo)}</div><div className="text-xs text-slate-500">{summary.completed_orders} orders</div></div>
            <div className="card"><div className="text-xs text-slate-500">Waiting for you</div><div className="text-xl font-bold text-amber-700">{formatNaira(summary.pending_total_kobo)}</div><div className="text-xs text-slate-500">{summary.pending_orders} orders · {summary.voided_orders} voided</div></div>
          </div>
          <Breakdown title="By payment method" data={summary.by_method} />
          <Breakdown title="By where the order came from" data={summary.by_source} />
        </>
      )}
      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-slate-600">Live</h3>
        {feed.length === 0 ? <p className="text-sm text-slate-400">New orders appear here as they happen.</p> : (
          <ul className="space-y-1.5 text-sm">
            {feed.map((f, i) => <li key={`${f.at}-${i}`}><span className="text-xs text-slate-400">{new Date(f.at).toLocaleTimeString()}</span> {f.text}</li>)}
          </ul>
        )}
      </div>
    </div>
  )
}
