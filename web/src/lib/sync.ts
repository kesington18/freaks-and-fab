import { ApiError, NetworkError, api } from './api'
import { db, getMeta, setMeta, type QueuedOrder } from './db'
import type { CatalogPack, OrderPayload, OrderSource } from '../types'

export const BATCH_SIZE = 25
const KEEP_SYNCED = 50
/** Server answers that mean "try again later", not "this sale is invalid". */
const TRANSIENT_CODES = new Set(['INTEGRITY_ERROR'])
/** Rejections where the pack really is gone, so it must stay blocked on this tablet. */
const PACK_GONE_CODES = new Set(['PACK_UNAVAILABLE', 'PACK_CONFLICT'])

export interface SyncReport {
  sent: number
  synced: number
  rejected: number
  offline: boolean
  unauthorized: boolean
  error?: string
}

/**
 * Save a finished sale on the device FIRST. Only after this resolves may the UI say "saved":
 * IndexedDB is on disk, so the sale survives the tablet being switched off.
 */
export async function enqueueOrder(payload: OrderPayload, staffId: string): Promise<QueuedOrder> {
  const row: QueuedOrder = {
    clientEventId: payload.client_event_id,
    staffId,
    status: 'queued',
    payload,
    createdAt: payload.created_at,
    attempts: 0,
  }
  await db.transaction('rw', db.queue, db.used, db.packs, async () => {
    row.id = await db.queue.add(row)
    for (const item of payload.items) {
      await db.used.put({ code: item.pack_code, clientEventId: payload.client_event_id })
      await db.packs.delete(item.pack_code)
    }
  })
  return row
}

export function pendingCount(staffId: string): Promise<number> {
  return db.queue.where('staffId').equals(staffId).filter((o) => o.status === 'queued').count()
}

let running: Promise<SyncReport> | null = null

/** Send this cashier's queued sales. Never sends another cashier's sales under this login. */
export function syncNow(staffId: string): Promise<SyncReport> {
  if (running) return running
  running = doSync(staffId).finally(() => {
    running = null
  })
  return running
}

async function doSync(staffId: string): Promise<SyncReport> {
  const report: SyncReport = { sent: 0, synced: 0, rejected: 0, offline: false, unauthorized: false }
  const rows = await db.queue
    .where('staffId')
    .equals(staffId)
    .filter((o) => o.status === 'queued')
    .limit(BATCH_SIZE)
    .toArray()
  if (rows.length === 0) return report
  report.sent = rows.length

  let results
  try {
    results = (await api.syncOrders(rows.map((r) => r.payload))).results
  } catch (e) {
    await bumpAttempts(rows, e instanceof Error ? e.message : 'failed')
    if (e instanceof NetworkError) report.offline = true
    else if (e instanceof ApiError && e.status === 401) report.unauthorized = true
    else report.error = e instanceof Error ? e.message : 'Sync failed'
    return report
  }

  const byId = new Map(results.map((r) => [r.client_event_id, r]))
  const now = new Date().toISOString()
  for (const row of rows) {
    const result = byId.get(row.clientEventId)
    if (!result) {
      await db.queue.update(row.id!, { attempts: row.attempts + 1, lastError: 'No answer for this sale' })
      continue
    }
    if (result.outcome === 'CREATED' || result.outcome === 'DUPLICATE') {
      await db.queue.update(row.id!, {
        status: 'synced',
        syncedAt: now,
        orderId: result.order_id ?? undefined,
        resultStatus: result.status ?? undefined,
        lastError: undefined,
        errorCode: undefined,
      })
      await db.used.where('clientEventId').equals(row.clientEventId).delete()
      report.synced += 1
    } else if (result.error_code && TRANSIENT_CODES.has(result.error_code)) {
      await db.queue.update(row.id!, { attempts: row.attempts + 1, lastError: result.detail ?? result.error_code })
    } else {
      await db.queue.update(row.id!, {
        status: 'rejected',
        attempts: row.attempts + 1,
        errorCode: result.error_code ?? undefined,
        lastError: result.detail ?? result.error_code ?? 'Rejected',
      })
      if (!result.error_code || !PACK_GONE_CODES.has(result.error_code)) {
        for (const item of row.payload.items) await db.used.delete(item.pack_code)
      }
      report.rejected += 1
    }
  }
  await pruneSynced()
  return report
}

async function bumpAttempts(rows: QueuedOrder[], message: string): Promise<void> {
  for (const row of rows) await db.queue.update(row.id!, { attempts: row.attempts + 1, lastError: message })
}

async function pruneSynced(): Promise<void> {
  const synced = await db.queue.where('status').equals('synced').toArray()
  if (synced.length <= KEEP_SYNCED) return
  synced.sort((a, b) => (a.syncedAt ?? '').localeCompare(b.syncedAt ?? ''))
  await db.queue.bulkDelete(synced.slice(0, synced.length - KEEP_SYNCED).map((o) => o.id!))
}

/** Delay before the next automatic attempt: 20s, doubling to 5 minutes while the network keeps failing. */
export function nextDelayMs(failures: number): number {
  return Math.min(20_000 * 2 ** Math.max(0, failures), 300_000)
}

/** Remove a rejected sale from the list after the cashier has read why it failed. */
export async function dismissRejected(id: number): Promise<void> {
  const row = await db.queue.get(id)
  if (row?.status === 'rejected') {
    await db.queue.delete(id)
    for (const item of row.payload.items) await db.used.delete(item.pack_code)
  }
}

// ---------------------------------------------------------------- local copies of server lists
export async function refreshCatalog(): Promise<number> {
  const { packs } = await api.catalog()
  const used = new Set((await db.used.toArray()).map((u) => u.code))
  const fresh: CatalogPack[] = packs.filter((p) => !used.has(p.code))
  await db.transaction('rw', db.packs, async () => {
    await db.packs.clear()
    await db.packs.bulkPut(fresh)
  })
  await setMeta('catalogAt', new Date().toISOString())
  return fresh.length
}

export async function refreshSources(): Promise<OrderSource[]> {
  const sources = await api.orderSources()
  await setMeta('sources', sources)
  return sources
}

export async function cachedSources(): Promise<OrderSource[]> {
  return (await getMeta<OrderSource[]>('sources')) ?? [
    { code: 'WALK_IN', name: 'Walk-in', is_platform: false, is_active: true },
    { code: 'PHONE_ORDER', name: 'Phone order', is_platform: false, is_active: true },
  ]
}
