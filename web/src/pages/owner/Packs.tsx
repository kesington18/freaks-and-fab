import { useEffect, useState } from 'react'
import { api } from '../../lib/api'
import { Field, Notice, PinDialog } from '../../components/ui'
import type { MenuItem } from '../../types'

export function Packs() {
  const [items, setItems] = useState<MenuItem[]>([])
  const [itemId, setItemId] = useState('')
  const [qty, setQty] = useState('20')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null)
  const [pdf, setPdf] = useState<string | null>(null)
  const [spoilCode, setSpoilCode] = useState('')
  const [spoilReason, setSpoilReason] = useState('')
  const [spoiling, setSpoiling] = useState(false)

  useEffect(() => {
    api.menuItemsAll().then((r) => {
      const active = r.filter((i) => i.is_active)
      setItems(active)
      if (active[0]) setItemId(active[0].id)
    }).catch((e: Error) => setNotice({ ok: false, text: e.message }))
  }, [])

  async function makeLabels() {
    const n = Number(qty)
    if (!itemId || !Number.isInteger(n) || n < 1) return setNotice({ ok: false, text: 'Choose an item and a quantity' })
    setBusy(true)
    setNotice(null)
    try {
      const blob = await api.createBatch(itemId, n)
      if (pdf) URL.revokeObjectURL(pdf)
      setPdf(URL.createObjectURL(blob))
      setNotice({ ok: true, text: `${n} labels created. Print the PDF at 100% (actual size) on 40×30 mm labels.` })
    } catch (e) {
      setNotice({ ok: false, text: e instanceof Error ? e.message : 'Could not create labels' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">Labels</h2>
      <div className="card space-y-3">
        <p className="text-sm text-slate-600">Print only the labels you will use today. Unsold labelled packs stay valid for tomorrow.</p>
        <Field label="Menu item">
          <select className="input" value={itemId} onChange={(e) => setItemId(e.target.value)}>
            {items.map((i) => <option key={i.id} value={i.id}>{i.name} ({i.code})</option>)}
          </select>
        </Field>
        <Field label="How many labels"><input className="input" inputMode="numeric" value={qty} onChange={(e) => setQty(e.target.value.replace(/\D/g, ''))} /></Field>
        <button className="btn-primary w-full" onClick={() => void makeLabels()} disabled={busy}>{busy ? 'Creating…' : 'Create labels'}</button>
        {notice && <Notice kind={notice.ok ? 'ok' : 'error'}>{notice.text}</Notice>}
        {pdf && <a className="btn-secondary w-full" href={pdf} target="_blank" rel="noreferrer" download="labels.pdf">Open / download the PDF</a>}
      </div>

      <h2 className="text-lg font-semibold">Mark a pack spoiled</h2>
      <div className="card space-y-3">
        <p className="text-sm text-slate-600">For packs that are thrown away. They can never be sold afterwards. Look at the pack before you approve.</p>
        <Field label="Pack code"><input className="input" autoCapitalize="characters" value={spoilCode} onChange={(e) => setSpoilCode(e.target.value.toUpperCase())} /></Field>
        <Field label="Reason"><input className="input" value={spoilReason} onChange={(e) => setSpoilReason(e.target.value)} /></Field>
        <button className="btn-danger w-full" disabled={spoilCode.length < 6 || spoilReason.trim().length < 3} onClick={() => setSpoiling(true)}>Mark spoiled</button>
      </div>
      {spoiling && (
        <PinDialog
          title={`Spoil ${spoilCode}`}
          confirmLabel="Mark spoiled"
          onClose={() => setSpoiling(false)}
          onSubmit={async (pin) => {
            await api.spoilPack(spoilCode, pin, spoilReason.trim())
            setNotice({ ok: true, text: `${spoilCode} marked spoiled.` })
            setSpoilCode('')
            setSpoilReason('')
          }}
        />
      )}
    </div>
  )
}
