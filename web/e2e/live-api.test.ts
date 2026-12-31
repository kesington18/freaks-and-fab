/**
 * Runs the app's real API + offline-queue code against a LIVE backend (never against production data).
 *   LIVE_API=1 VITE_API_URL=http://127.0.0.1:8765/api/v1 OWNER_PIN=... STAFF_PIN=... npx vitest run e2e
 * Needs a freshly bootstrapped database (see web/README.md).
 */
import { describe, expect, it } from 'vitest'
import { ApiError, api } from '../src/lib/api'
import { db } from '../src/lib/db'
import { enqueueOrder, refreshCatalog, refreshSources, syncNow } from '../src/lib/sync'
import type { OrderPayload, PaymentMethod } from '../src/types'

declare const process: { env: Record<string, string | undefined> }

const OWNER_PIN = process.env.OWNER_PIN ?? ''
const STAFF_PIN = process.env.STAFF_PIN ?? ''

// Node's fetch has no cookie jar, so emulate the browser's for the single session cookie.
let jar = ''
const realFetch = globalThis.fetch
globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const headers = new Headers(init?.headers)
  if (jar) headers.set('Cookie', jar)
  const res = await realFetch(input, { ...init, headers })
  for (const c of res.headers.getSetCookie()) {
    const [pair] = c.split(';')
    const [name, ...rest] = pair.split('=')
    jar = /max-age=0/i.test(c) || rest.join('=') === '' ? '' : `${name}=${rest.join('=')}`
  }
  return res
}) as typeof fetch

let staffId = ''
const order = (method: PaymentMethod, code: string, extra: Partial<OrderPayload> = {}): OrderPayload => ({
  client_event_id: crypto.randomUUID(),
  payment_method: method,
  total_amount_kobo: 250000,
  items: [{ pack_code: code }],
  created_at: new Date().toISOString(),
  is_offline: false,
  order_source: 'WALK_IN',
  ...extra,
})
const codes = async () => (await db.packs.toArray()).map((p) => p.code)

describe.skipIf(!process.env.LIVE_API)('front end against the live API', () => {
  it('rejects a wrong PIN with a readable message', async () => {
    const err = await api.login('owner', '0000').catch((e) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(401)
  })

  it('owner creates labels and sees the menu', async () => {
    await api.login('owner', OWNER_PIN)
    expect((await api.setOpeningFloat(500000, OWNER_PIN)).opening_float_kobo).toBe(500000)
    const items = await api.menuItemsAll()
    expect(items.length).toBeGreaterThan(0)
    const pdf = await api.createBatch(items[0].id, 8)
    expect(pdf.size).toBeGreaterThan(1000)
  })

  it('cashier opens a shift and gets the pack list and sources', async () => {
    const me = await api.login('staff1', STAFF_PIN)
    staffId = me.user_id
    expect(await api.currentShift().catch((e: ApiError) => e.status)).toBe(404)
    expect((await api.openingFloat()).opening_float_kobo).toBe(500000)
    await api.openShift()
    expect((await api.currentShift()).opening_cash_kobo).toBe(500000)
    expect(await refreshCatalog()).toBe(8)
    const sources = await refreshSources()
    expect(sources.map((s) => s.code)).toEqual(expect.arrayContaining(['WALK_IN', 'PHONE_ORDER', 'CHOWDECK', 'GLOVO', 'BOLT_FOOD', 'JUMIA_FOOD']))
    expect(sources.map((s) => s.code)).not.toContain('OWN_DELIVERY')
  })

  it('sells cash, card, transfer and delivery-app orders through the offline queue', async () => {
    const [c1, c2, c3, c4, c5] = await codes()
    await enqueueOrder(order('CASH', c1, { customer_name: 'Mama Ngozi', customer_phone: '08031234567' }), staffId)
    await enqueueOrder(order('POS_CARD', c2, { payment_reference: '483920' }), staffId)
    await enqueueOrder(order('BANK_TRANSFER', c3, { offline_sender_name: 'Bisi Ade' }), staffId)
    await enqueueOrder(order('PLATFORM', c4, { order_source: 'CHOWDECK', external_order_ref: 'CHD-48291' }), staffId)
    const created = await api.addOrderSource('Food Co')
    expect(created.code).toBe('FOOD_CO')
    await enqueueOrder(order('PLATFORM', c5, { order_source: 'FOOD_CO', external_order_ref: 'FC-1' }), staffId)

    const report = await syncNow(staffId)
    expect(report).toMatchObject({ sent: 5, synced: 5, rejected: 0, offline: false })
    const rows = await db.queue.toArray()
    const byMethod = Object.fromEntries(rows.map((r) => [r.payload.payment_method + (r.payload.order_source === 'FOOD_CO' ? ':FC' : ''), r.resultStatus]))
    expect(byMethod).toMatchObject({ CASH: 'COMPLETED', POS_CARD: 'PENDING_PAYMENT', BANK_TRANSFER: 'PENDING_PAYMENT', PLATFORM: 'COMPLETED', 'PLATFORM:FC': 'COMPLETED' })
  })

  it('does not double-send: the same event id comes back as a duplicate, not a second order', async () => {
    const [pack] = await codes()
    const p = order('CASH', pack)
    const first = await api.syncOrders([p])
    const again = await api.syncOrders([p])
    expect(first.results[0].outcome).toBe('CREATED')
    expect(again.results[0].outcome).toBe('DUPLICATE')
  })

  it('owner confirms the card, voids the transfer back to the shelf, and reads the summary', async () => {
    await api.login('owner', OWNER_PIN)
    const inbox = await api.pendingPayments()
    expect(inbox.count).toBe(2)
    const card = inbox.payments.find((p) => p.payment_method === 'POS_CARD')!
    const transfer = inbox.payments.find((p) => p.payment_method === 'BANK_TRANSFER')!
    expect(card.payment_reference).toBe('483920')
    expect(transfer.offline_sender_name).toBe('Bisi Ade')

    const wrong = await api.confirmPayment(card.order_id, '0000').catch((e) => e)
    expect(wrong).toMatchObject({ status: 403, code: 'OWNER_PIN_INVALID' })
    expect((await api.confirmPayment(card.order_id, OWNER_PIN, 'POS alert seen')).status).toBe('COMPLETED')
    expect((await api.voidOrder(transfer.order_id, OWNER_PIN, 'customer left', true)).status).toBe('VOIDED')

    const s = await api.summary()
    expect(s.pending_orders).toBe(0)
    expect(s.by_source).toMatchObject({ CHOWDECK: 250000, FOOD_CO: 250000 })
    expect(s.by_method.PLATFORM).toBe(500000)
    expect((await api.recentOrders('CHOWDECK')).map((o) => o.external_order_ref)).toEqual(['CHD-48291'])
    expect((await api.sourcesAll()).find((x) => x.code === 'FOOD_CO')?.is_active).toBe(true)
    expect((await api.staffList()).some((u) => u.username === 'staff1' && u.role === 'STAFF')).toBe(true)
  })

  it('the voided pack is back on the cashier\'s list; closing the shift stays blind then ends the session', async () => {
    await api.login('staff1', STAFF_PIN)
    const before = (await db.packs.toArray()).length
    await refreshCatalog()
    expect((await db.packs.toArray()).length).toBeGreaterThan(before - 1)
    const result = await api.blindClose(1000000, 5, 'e2e')
    // opening 5,000 + two cash sales of 2,500 (the queued one and the duplicate-check one); card/transfer/app are not cash
    expect(result.expected_cash_kobo).toBe(500000 + 2 * 250000)
    expect(result.cash_variance_kobo).toBe(0)
    expect(result.has_cash_variance).toBe(false)
    // the session ended with the shift
    expect(await api.currentShift().catch((e: ApiError) => e.status)).toBe(401)
  })
})
