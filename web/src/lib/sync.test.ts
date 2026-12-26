import { beforeEach, describe, expect, it, vi } from 'vitest'
import { db } from './db'
import { dismissRejected, enqueueOrder, nextDelayMs, pendingCount, refreshCatalog, syncNow } from './sync'
import type { OrderPayload } from '../types'

function payload(id: string, code: string): OrderPayload {
  return {
    client_event_id: id,
    payment_method: 'CASH',
    total_amount_kobo: 150000,
    items: [{ pack_code: code }],
    created_at: new Date().toISOString(),
    is_offline: true,
    order_source: 'WALK_IN',
  }
}

function mockFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  vi.stubGlobal('fetch', vi.fn((url: string, init: RequestInit) => Promise.resolve(handler(url, init))))
}
const jsonRes = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
const result = (id: string, outcome: string, extra: object = {}) => ({
  client_event_id: id, outcome, order_id: outcome === 'REJECTED' ? null : 'order-' + id, status: outcome === 'REJECTED' ? null : 'COMPLETED',
  reconcile_outcome: null, error_code: null, detail: null, warnings: [], ...extra,
})

beforeEach(async () => {
  vi.unstubAllGlobals()
  await Promise.all([db.queue.clear(), db.packs.clear(), db.used.clear(), db.meta.clear()])
})

describe('offline queue', () => {
  it('saves the sale on the device first and blocks the same pack locally', async () => {
    await db.packs.put({ code: 'JOL-1', menu_item_id: 'm', menu_item_name: 'Jollof', price_kobo: 150000 })
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    expect(await pendingCount('ada')).toBe(1)
    expect(await db.used.get('JOL-1')).toBeTruthy()
    expect(await db.packs.get('JOL-1')).toBeUndefined()
  })

  it('keeps everything when the network is down, then sends it when back', async () => {
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    mockFetch(() => { throw new TypeError('Failed to fetch') })
    const down = await syncNow('ada')
    expect(down.offline).toBe(true)
    expect(await pendingCount('ada')).toBe(1)
    expect((await db.queue.toArray())[0].attempts).toBe(1)

    mockFetch(() => jsonRes({ results: [result('evt-00000001', 'CREATED')] }))
    const up = await syncNow('ada')
    expect(up.synced).toBe(1)
    expect(await pendingCount('ada')).toBe(0)
    expect((await db.queue.toArray())[0].status).toBe('synced')
    expect(await db.used.count()).toBe(0)
  })

  it("never sends another cashier's sales", async () => {
    await enqueueOrder(payload('evt-ada-0001', 'JOL-1'), 'ada')
    await enqueueOrder(payload('evt-bola-001', 'JOL-2'), 'bola')
    const seen: string[] = []
    mockFetch((_u, init) => {
      const orders = (JSON.parse(String(init.body)) as { orders: OrderPayload[] }).orders
      seen.push(...orders.map((o) => o.client_event_id))
      return jsonRes({ results: orders.map((o) => result(o.client_event_id, 'CREATED')) })
    })
    await syncNow('bola')
    expect(seen).toEqual(['evt-bola-001'])
    expect(await pendingCount('ada')).toBe(1)
  })

  it('marks a rejected sale, frees its pack unless the pack is really gone', async () => {
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    await enqueueOrder(payload('evt-00000002', 'JOL-2'), 'ada')
    mockFetch(() => jsonRes({ results: [
      result('evt-00000001', 'REJECTED', { error_code: 'TOTAL_MISMATCH', detail: 'price changed' }),
      result('evt-00000002', 'REJECTED', { error_code: 'PACK_UNAVAILABLE', detail: 'JOL-2 is SOLD' }),
    ] }))
    const r = await syncNow('ada')
    expect(r.rejected).toBe(2)
    expect(await db.used.get('JOL-1')).toBeUndefined() // can be re-rung
    expect(await db.used.get('JOL-2')).toBeTruthy() // sold elsewhere: stays blocked
    const rows = await db.queue.toArray()
    expect(rows.every((o) => o.status === 'rejected')).toBe(true)
    await dismissRejected(rows[1].id!)
    expect(await db.queue.count()).toBe(1)
    expect(await db.used.get('JOL-2')).toBeUndefined()
  })

  it('reports an expired session without losing the queue', async () => {
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    mockFetch(() => jsonRes({ detail: 'Invalid or expired session' }, 401))
    const r = await syncNow('ada')
    expect(r.unauthorized).toBe(true)
    expect(await pendingCount('ada')).toBe(1)
  })

  it('does not run two syncs at once', async () => {
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    let calls = 0
    mockFetch(() => { calls += 1; return jsonRes({ results: [result('evt-00000001', 'CREATED')] }) })
    await Promise.all([syncNow('ada'), syncNow('ada'), syncNow('ada')])
    expect(calls).toBe(1)
  })

  it('refreshes the pack list without bringing back packs sold on this tablet', async () => {
    await enqueueOrder(payload('evt-00000001', 'JOL-1'), 'ada')
    mockFetch(() => jsonRes({ generated_at: 'x', truncated: false, packs: [
      { code: 'JOL-1', menu_item_id: 'm', menu_item_name: 'Jollof', price_kobo: 150000 },
      { code: 'JOL-2', menu_item_id: 'm', menu_item_name: 'Jollof', price_kobo: 150000 },
    ] }))
    expect(await refreshCatalog()).toBe(1)
    expect((await db.packs.toArray()).map((p) => p.code)).toEqual(['JOL-2'])
  })

  it('backs off while the network keeps failing', () => {
    expect([0, 1, 2, 10].map(nextDelayMs)).toEqual([20_000, 40_000, 80_000, 300_000])
  })
})
