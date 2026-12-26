import Dexie, { type Table } from 'dexie'
import type { CatalogPack, OrderPayload, OrderStatus } from '../types'

export type QueueStatus = 'queued' | 'rejected' | 'synced'

export interface QueuedOrder {
  id?: number
  clientEventId: string
  staffId: string
  status: QueueStatus
  payload: OrderPayload
  createdAt: string
  attempts: number
  lastError?: string
  errorCode?: string
  orderId?: string
  resultStatus?: OrderStatus
  syncedAt?: string
}

export interface MetaRow {
  key: string
  value: unknown
}

export interface UsedPack {
  code: string
  clientEventId: string
}

class FabDB extends Dexie {
  queue!: Table<QueuedOrder, number>
  packs!: Table<CatalogPack, string>
  meta!: Table<MetaRow, string>
  used!: Table<UsedPack, string>

  constructor() {
    super('freaks-and-fab')
    // queue: sales waiting to be sent (and recent history). packs: unsold-pack list for offline scanning.
    // used: packs already sold on THIS tablet but not yet synced (stops double-selling while offline).
    this.version(1).stores({
      queue: '++id, &clientEventId, staffId, status',
      packs: 'code',
      meta: 'key',
      used: 'code, clientEventId',
    })
  }
}

export const db = new FabDB()

export async function getMeta<T>(key: string): Promise<T | undefined> {
  return (await db.meta.get(key))?.value as T | undefined
}

export async function setMeta(key: string, value: unknown): Promise<void> {
  await db.meta.put({ key, value })
}

export async function delMeta(key: string): Promise<void> {
  await db.meta.delete(key)
}
