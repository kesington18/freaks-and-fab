import { useLiveQuery } from 'dexie-react-hooks'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { ApiError, api } from '../../lib/api'
import { db, getMeta, setMeta } from '../../lib/db'
import { formatNaira } from '../../lib/money'
import { useSession } from '../../lib/session'
import { cachedSources, enqueueOrder, refreshCatalog, refreshSources, syncNow } from '../../lib/sync'
import { Scanner } from '../../components/Scanner'
import { Field, Notice, METHOD_LABEL, type NoticeKind } from '../../components/ui'
import type { OrderPayload, OrderSource, PaymentMethod } from '../../types'

interface CartLine {
  code: string
  name: string
  priceKobo: number
}
const METHODS: PaymentMethod[] = ['CASH', 'POS_CARD', 'BANK_TRANSFER', 'PLATFORM']

export function Sell() {
  const { user } = useSession()
  const staffId = user!.id
  const cartKey = `cart:${staffId}`
  const [cart, setCart] = useState<CartLine[]>([])
  const [cartLoaded, setCartLoaded] = useState(false)
  const [camera, setCamera] = useState(false)
  const [manual, setManual] = useState('')
  const [notice, setNotice] = useState<{ kind: NoticeKind; text: string } | null>(null)

  const [sources, setSources] = useState<OrderSource[]>([])
  const [method, setMethod] = useState<PaymentMethod>('CASH')
  const [sourceCode, setSourceCode] = useState('WALK_IN')
  const [customerName, setCustomerName] = useState('')
  const [customerPhone, setCustomerPhone] = useState('')
  const [senderName, setSenderName] = useState('')
  const [sessionRef, setSessionRef] = useState('')
  const [cardRef, setCardRef] = useState('')
  const [appRef, setAppRef] = useState('')
  const [newApp, setNewApp] = useState('')
  const [busy, setBusy] = useState(false)

  const queued = useLiveQuery(() => db.queue.where('staffId').equals(staffId).filter((o) => o.status === 'queued').count(), [staffId], 0)
  const total = useMemo(() => cart.reduce((s, l) => s + l.priceKobo, 0), [cart])
  const source = sources.find((s) => s.code === sourceCode)

  useEffect(() => {
    void getMeta<CartLine[]>(cartKey).then((c) => {
      setCart(c ?? [])
      setCartLoaded(true)
    })
    void cachedSources().then(setSources)
  }, [cartKey])
  useEffect(() => {
    if (cartLoaded) void setMeta(cartKey, cart) // the cart survives a reload or a power cut
  }, [cart, cartLoaded, cartKey])

  const say = (kind: NoticeKind, text: string) => setNotice({ kind, text })

  const handleCode = useCallback(
    async (raw: string) => {
      const code = raw.trim().toUpperCase()
      if (!code) return
      if (cart.some((l) => l.code === code)) return say('warn', `${code} is already in the cart`)
      if (await db.used.get(code)) return say('error', `${code} was already sold on this tablet`)
      let pack = await db.packs.get(code)
      if (!pack && navigator.onLine) {
        await refreshCatalog().catch(() => undefined) // maybe a newly printed batch
        pack = await db.packs.get(code)
      }
      if (!pack) return say('error', `${code} is not available: already sold, spoiled, or not on this tablet's list yet.`)
      setCart((c) => [...c, { code: pack!.code, name: pack!.menu_item_name, priceKobo: pack!.price_kobo }])
      setNotice(null)
    },
    [cart],
  )

  function chooseSource(code: string) {
    setSourceCode(code)
    const s = sources.find((x) => x.code === code)
    if (s?.is_platform) setMethod('PLATFORM')
    else if (method === 'PLATFORM') setMethod('CASH')
  }
  function chooseMethod(m: PaymentMethod) {
    setMethod(m)
    const platform = sources.find((s) => s.is_platform)
    if (m === 'PLATFORM' && !source?.is_platform && platform) setSourceCode(platform.code)
    if (m !== 'PLATFORM' && source?.is_platform) setSourceCode('WALK_IN')
  }

  async function addApp() {
    try {
      const created = await api.addOrderSource(newApp)
      const list = await refreshSources()
      setSources(list)
      setNewApp('')
      setSourceCode(created.code)
      setMethod('PLATFORM')
      say('ok', `${created.name} added. The owner has been told.`)
    } catch (e) {
      say('error', e instanceof ApiError ? e.message : 'Could not add the app. It needs the internet.')
    }
  }

  async function finish() {
    if (cart.length === 0) return say('error', 'Scan at least one pack')
    if (method === 'POS_CARD' && !cardRef.trim()) return say('error', 'Type the reference from the POS receipt')
    if (method === 'BANK_TRANSFER' && !senderName.trim()) return say('error', "Type the sender's account name")
    if (method === 'PLATFORM' && (!source?.is_platform || !appRef.trim())) return say('error', 'Choose the delivery app and type its order number')
    setBusy(true)
    const payload: OrderPayload = {
      client_event_id: crypto.randomUUID(),
      payment_method: method,
      total_amount_kobo: total,
      items: cart.map((l) => ({ pack_code: l.code })),
      created_at: new Date().toISOString(),
      is_offline: !navigator.onLine,
      order_source: sourceCode,
      ...(customerName.trim() && { customer_name: customerName.trim() }),
      ...(customerPhone.trim() && { customer_phone: customerPhone.trim() }),
      ...(method === 'BANK_TRANSFER' && { offline_sender_name: senderName.trim(), ...(sessionRef.trim() && { offline_transfer_session_id: sessionRef.trim() }) }),
      ...(method === 'POS_CARD' && { payment_reference: cardRef.trim() }),
      ...(method === 'PLATFORM' && { external_order_ref: appRef.trim() }),
    }
    try {
      await enqueueOrder(payload, staffId) // saved on the device before we say anything
      const amount = formatNaira(total)
      setCart([])
      setMethod('CASH')
      setSourceCode('WALK_IN')
      setCustomerName('')
      setCustomerPhone('')
      setSenderName('')
      setSessionRef('')
      setCardRef('')
      setAppRef('')
      say('ok', navigator.onLine ? `Saved ${amount}. Sending…` : `Saved ${amount} on this tablet. It will be sent when the internet is back.`)
      void syncNow(staffId)
    } catch {
      say('error', 'Could not save the sale on this tablet. Do not hand over the food; try again.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-4">
      {notice && <Notice kind={notice.kind}>{notice.text}</Notice>}
      {queued > 0 && (
        <Link to="/queue" className="block">
          <Notice kind="info">{queued} sale(s) waiting to be sent. Tap to see.</Notice>
        </Link>
      )}

      <div className="card space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="font-semibold">Scan packs</h2>
          <button className="btn-secondary !py-1.5" onClick={() => setCamera((c) => !c)}>
            {camera ? 'Stop camera' : 'Use camera'}
          </button>
        </div>
        {camera && <Scanner onCode={(c) => void handleCode(c)} />}
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            void handleCode(manual)
            setManual('')
          }}
        >
          <input className="input" placeholder="Type or scan a code" autoCapitalize="characters" autoCorrect="off" value={manual} onChange={(e) => setManual(e.target.value)} />
          <button className="btn-primary">Add</button>
        </form>
      </div>

      <div className="card">
        <h2 className="mb-2 font-semibold">Cart</h2>
        {cart.length === 0 ? (
          <p className="text-sm text-slate-500">Nothing scanned yet.</p>
        ) : (
          <ul className="divide-y divide-slate-100">
            {cart.map((l) => (
              <li key={l.code} className="flex items-center justify-between py-2">
                <div>
                  <div className="font-medium">{l.name}</div>
                  <div className="text-xs text-slate-500">{l.code}</div>
                </div>
                <div className="flex items-center gap-3">
                  <span>{formatNaira(l.priceKobo)}</span>
                  <button className="text-sm text-red-600" onClick={() => setCart((c) => c.filter((x) => x.code !== l.code))}>
                    Remove
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
        <div className="mt-3 flex items-center justify-between border-t border-slate-200 pt-3 text-lg font-bold">
          <span>Total</span>
          <span>{formatNaira(total)}</span>
        </div>
      </div>

      {cart.length > 0 && (
        <div className="card space-y-4">
          <div>
            <span className="label">Where is the order from?</span>
            <select className="input" value={sourceCode} onChange={(e) => chooseSource(e.target.value)}>
              {sources.map((s) => (
                <option key={s.code} value={s.code}>{s.name}</option>
              ))}
            </select>
            <details className="mt-2 text-sm">
              <summary className="cursor-pointer text-emerald-800">App not listed? Add it</summary>
              <div className="mt-2 flex gap-2">
                <input className="input" placeholder="App name" value={newApp} onChange={(e) => setNewApp(e.target.value)} />
                <button className="btn-secondary" onClick={() => void addApp()} disabled={newApp.trim().length < 2}>Add</button>
              </div>
            </details>
          </div>

          <div>
            <span className="label">How was it paid?</span>
            <div className="grid grid-cols-2 gap-2">
              {METHODS.map((m) => (
                <button key={m} className={method === m ? 'btn-primary' : 'btn-secondary'} onClick={() => chooseMethod(m)}>
                  {METHOD_LABEL[m]}
                </button>
              ))}
            </div>
          </div>

          {method === 'POS_CARD' && (
            <Field label="Receipt reference" hint="RRN, approval code, or the last 4 digits of the card: whichever the POS receipt shows">
              <input className="input" value={cardRef} onChange={(e) => setCardRef(e.target.value)} />
            </Field>
          )}
          {method === 'BANK_TRANSFER' && (
            <>
              <Field label="Sender's account name" hint="As shown on the customer's transfer receipt">
                <input className="input" value={senderName} onChange={(e) => setSenderName(e.target.value)} />
              </Field>
              <Field label="Session ID or reference (optional)">
                <input className="input" value={sessionRef} onChange={(e) => setSessionRef(e.target.value)} />
              </Field>
            </>
          )}
          {method === 'PLATFORM' && (
            <Field label={`${source?.name ?? 'App'} order number`}>
              <input className="input" value={appRef} onChange={(e) => setAppRef(e.target.value)} />
            </Field>
          )}
          {(method === 'POS_CARD' || method === 'BANK_TRANSFER') && <Notice kind="info">The owner will confirm this payment. You can hand over the food.</Notice>}

          <details className="text-sm">
            <summary className="cursor-pointer text-emerald-800">Customer details (optional)</summary>
            <div className="mt-2 space-y-3">
              <Field label="Name"><input className="input" value={customerName} onChange={(e) => setCustomerName(e.target.value)} /></Field>
              <Field label="Phone / WhatsApp"><input className="input" inputMode="tel" value={customerPhone} onChange={(e) => setCustomerPhone(e.target.value)} /></Field>
            </div>
          </details>

          <button className="btn-primary w-full !py-3 text-base" onClick={() => void finish()} disabled={busy}>
            {busy ? 'Saving…' : `Complete sale · ${formatNaira(total)}`}
          </button>
        </div>
      )}
    </div>
  )
}
