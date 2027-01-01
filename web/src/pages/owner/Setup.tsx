import { useCallback, useEffect, useState } from 'react'
import { api } from '../../lib/api'
import { formatNaira, nairaToKobo } from '../../lib/money'
import { Field, Notice, PinDialog } from '../../components/ui'
import type { MenuItem, OrderSource, StaffMember } from '../../types'

type PinAction = { title: string; run: (pin: string) => Promise<unknown> } | null

export function Setup() {
  const [menu, setMenu] = useState<MenuItem[]>([])
  const [sources, setSources] = useState<OrderSource[]>([])
  const [staff, setStaff] = useState<StaffMember[]>([])
  const [floatKobo, setFloatKobo] = useState<number | null>(null)
  const [floatInput, setFloatInput] = useState('')
  const [resetInfo, setResetInfo] = useState<{ code: string; minutes: number } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pinAction, setPinAction] = useState<PinAction>(null)

  const [itemCode, setItemCode] = useState('')
  const [itemName, setItemName] = useState('')
  const [itemPrice, setItemPrice] = useState('')
  const [username, setUsername] = useState('')
  const [fullName, setFullName] = useState('')
  const [pin, setPin] = useState('')

  const load = useCallback(() => {
    Promise.all([api.menuItemsAll(), api.sourcesAll(), api.staffList(), api.getSettings()])
      .then(([m, s, st, cfg]) => { setMenu(m); setSources(s); setStaff(st); setFloatKobo(cfg.opening_float_kobo); setError(null) })
      .catch((e: Error) => setError(e.message))
  }, [])
  useEffect(load, [load])

  const guard = async (fn: () => Promise<unknown>) => {
    try { await fn(); load() } catch (e) { setError(e instanceof Error ? e.message : 'Failed') }
  }

  async function addItem() {
    const kobo = nairaToKobo(itemPrice)
    if (!kobo) return setError('Type the price in naira, e.g. 2500')
    await guard(async () => { await api.createMenuItem(itemCode, itemName, kobo); setItemCode(''); setItemName(''); setItemPrice('') })
  }
  function changePrice(i: MenuItem) {
    const typed = window.prompt(`New price for ${i.name} (₦). Applies to labels printed from now on.`, String(i.price_kobo / 100))
    const kobo = typed ? nairaToKobo(typed) : null
    if (kobo) void guard(() => api.updateMenuItem(i.id, { price_kobo: kobo }))
  }

  return (
    <div className="space-y-6">
      {error && <Notice kind="error">{error}</Notice>}

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">Till float</h2>
        <div className="card space-y-3 text-sm">
          <p className="text-slate-600">Every shift starts with this much cash. Cashiers cannot change it.</p>
          <div className="text-xl font-bold">{floatKobo === null ? '…' : formatNaira(floatKobo)}</div>
          <Field label="New float (₦)"><input className="input" inputMode="decimal" value={floatInput} onChange={(e) => setFloatInput(e.target.value)} /></Field>
          <button className="btn-secondary w-full" disabled={nairaToKobo(floatInput) === null} onClick={() => {
            const kobo = nairaToKobo(floatInput)
            if (kobo !== null) setPinAction({ title: `Set the till float to ${formatNaira(kobo)}`, run: async (op) => { await api.setOpeningFloat(kobo, op); setFloatInput('') } })
          }}>Change float</button>
        </div>
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">Menu</h2>
        {menu.map((i) => (
          <div key={i.id} className={`card flex items-center justify-between text-sm ${i.is_active ? '' : 'opacity-60'}`}>
            <div><b>{i.name}</b> <span className="text-slate-500">({i.code})</span><div>{formatNaira(i.price_kobo)}</div></div>
            <div className="flex gap-2">
              <button className="btn-secondary !py-1.5" onClick={() => changePrice(i)}>Price</button>
              <button className="btn-secondary !py-1.5" onClick={() => void guard(() => api.updateMenuItem(i.id, { is_active: !i.is_active }))}>{i.is_active ? 'Hide' : 'Show'}</button>
            </div>
          </div>
        ))}
        <details className="card text-sm">
          <summary className="cursor-pointer font-semibold text-emerald-800">Add a menu item</summary>
          <div className="mt-3 space-y-3">
            <Field label="Short code (2–8 letters)"><input className="input" value={itemCode} onChange={(e) => setItemCode(e.target.value.replace(/[^a-zA-Z]/g, '').toUpperCase())} maxLength={8} /></Field>
            <Field label="Name"><input className="input" value={itemName} onChange={(e) => setItemName(e.target.value)} /></Field>
            <Field label="Price (₦)"><input className="input" inputMode="decimal" value={itemPrice} onChange={(e) => setItemPrice(e.target.value)} /></Field>
            <button className="btn-primary w-full" disabled={itemCode.length < 2 || itemName.trim().length < 2 || !itemPrice} onClick={() => void addItem()}>Add item</button>
          </div>
        </details>
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">Delivery apps &amp; order sources</h2>
        <p className="text-sm text-slate-600">Staff can add a new app at the till; you are told, and can switch it off here.</p>
        <div className="card divide-y divide-slate-100 text-sm">
          {sources.map((s) => (
            <div key={s.code} className="flex items-center justify-between py-2">
              <span className={s.is_active ? '' : 'text-slate-400 line-through'}>{s.name}{s.is_platform ? ' · app' : ''}</span>
              {s.code !== 'WALK_IN' && s.code !== 'PHONE_ORDER' && (
                <button className="btn-secondary !py-1" onClick={() => void guard(() => api.setSourceActive(s.code, !s.is_active))}>{s.is_active ? 'Switch off' : 'Switch on'}</button>
              )}
            </div>
          ))}
        </div>
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">Cashiers</h2>
        {staff.filter((s) => s.role === 'STAFF').map((s) => (
          <div key={s.id} className={`card flex items-center justify-between text-sm ${s.is_active ? '' : 'opacity-60'}`}>
            <div><b>{s.full_name}</b> <span className="text-slate-500">@{s.username}</span>{s.locked && <span className="ml-2 text-red-700">locked</span>}</div>
            <div className="flex gap-2">
              <button className="btn-secondary !py-1.5" onClick={() => {
                const np = window.prompt(`New 4-digit PIN for ${s.full_name}`)
                if (np && /^\d{4}$/.test(np)) setPinAction({ title: `Reset PIN for ${s.full_name}`, run: (op) => api.resetStaffPin(s.id, np, op) })
                else if (np) setError('The PIN must be exactly 4 digits')
              }}>Reset PIN</button>
              <button className="btn-secondary !py-1.5" onClick={() => setPinAction({ title: `${s.is_active ? 'Deactivate' : 'Reactivate'} ${s.full_name}`, run: (op) => api.setStaffActive(s.id, !s.is_active, op) })}>{s.is_active ? 'Deactivate' : 'Activate'}</button>
            </div>
          </div>
        ))}
        <details className="card text-sm">
          <summary className="cursor-pointer font-semibold text-emerald-800">Add a cashier</summary>
          <div className="mt-3 space-y-3">
            <Field label="Username" hint="Lowercase letters, digits, . _ -"><input className="input" autoCapitalize="none" value={username} onChange={(e) => setUsername(e.target.value.toLowerCase())} /></Field>
            <Field label="Full name"><input className="input" value={fullName} onChange={(e) => setFullName(e.target.value)} /></Field>
            <Field label="4-digit PIN" hint="Not repeated (1111) or in sequence (1234)"><input className="input" type="password" inputMode="numeric" maxLength={4} value={pin} onChange={(e) => setPin(e.target.value.replace(/\D/g, ''))} /></Field>
            <button className="btn-primary w-full" disabled={username.length < 3 || fullName.trim().length < 2 || pin.length !== 4} onClick={() => setPinAction({ title: `Create cashier ${fullName}`, run: async (op) => { await api.createStaff(username, fullName.trim(), pin, op); setUsername(''); setFullName(''); setPin('') } })}>Add cashier</button>
          </div>
        </details>
      </section>

      <section className="space-y-3">
        <h2 className="text-lg font-semibold">My login (owner)</h2>
        <div className="card space-y-3 text-sm">
          <p className="text-slate-600">To change your username or PIN, the app gives you a one-time code. Send that code to the shop's Telegram bot and answer its questions there.</p>
          {resetInfo && <Notice kind="ok">Send this code to the Telegram bot: <b className="text-lg tracking-widest">{resetInfo.code}</b>. It works once, for {resetInfo.minutes} minutes.</Notice>}
          <div className="flex gap-2">
            {(['PIN', 'USERNAME'] as const).map((kind) => (
              <button key={kind} className="btn-secondary flex-1" onClick={() => { setResetInfo(null); setPinAction({ title: kind === 'PIN' ? 'Change my PIN' : 'Change my username', run: async (op) => { const r = await api.startCredentialReset(kind, op); setResetInfo({ code: r.code, minutes: Math.round(r.expires_in_seconds / 60) }) } }) }}>
                {kind === 'PIN' ? 'Change my PIN' : 'Change my username'}
              </button>
            ))}
          </div>
        </div>
      </section>

      {pinAction && <PinDialog title={pinAction.title} onClose={() => setPinAction(null)} onSubmit={async (op) => { await pinAction.run(op); load() }} />}
    </div>
  )
}
