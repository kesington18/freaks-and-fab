import { useEffect, useRef, useState } from 'react'
import { API_BASE, UNAUTHORIZED_EVENT } from './api'
import { nextDelayMs, refreshCatalog, refreshSources, syncNow } from './sync'
import type { User } from '../types'

export function useOnline(): boolean {
  const [online, setOnline] = useState(navigator.onLine)
  useEffect(() => {
    const on = () => setOnline(true)
    const off = () => setOnline(false)
    window.addEventListener('online', on)
    window.addEventListener('offline', off)
    return () => {
      window.removeEventListener('online', on)
      window.removeEventListener('offline', off)
    }
  }, [])
  return online
}

/** Keeps a cashier's queued sales flowing: on start, when the network returns, and on a back-off timer. */
export function useSyncWorker(user: User | null): void {
  useEffect(() => {
    if (!user || user.role !== 'STAFF') return
    let stopped = false
    let failures = 0
    let timer: number | undefined
    const tick = async () => {
      if (stopped) return
      let delay = 20_000
      if (navigator.onLine) {
        const report = await syncNow(user.id)
        if (report.offline || report.error) {
          failures += 1
          delay = nextDelayMs(failures)
        } else {
          failures = 0
        }
        if (report.unauthorized) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT))
      }
      timer = window.setTimeout(() => void tick(), delay)
    }
    const kick = () => {
      window.clearTimeout(timer)
      failures = 0
      void tick()
    }
    void tick()
    window.addEventListener('online', kick)
    return () => {
      stopped = true
      window.clearTimeout(timer)
      window.removeEventListener('online', kick)
    }
  }, [user])
}

/** Refreshes the offline pack list and the order-source list while online. */
export function useCatalogRefresh(user: User | null): void {
  useEffect(() => {
    if (!user || user.role !== 'STAFF') return
    const run = () => {
      if (!navigator.onLine) return
      refreshCatalog().catch(() => undefined)
      refreshSources().catch(() => undefined)
    }
    run()
    const timer = window.setInterval(run, 60_000)
    window.addEventListener('online', run)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('online', run)
    }
  }, [user])
}

export const OWNER_EVENTS = ['order_created', 'order_updated', 'order_voided', 'pack_spoiled', 'order_source_added'] as const
export interface LiveEvent {
  kind: string
  at: string
  data: Record<string, unknown>
}

/** Owner's live stream (Server-Sent Events). The session cookie authenticates it. */
export function useOwnerEvents(enabled: boolean, onEvent: (e: LiveEvent) => void): void {
  const handler = useRef(onEvent)
  handler.current = onEvent
  useEffect(() => {
    if (!enabled) return
    const source = new EventSource(`${API_BASE}/owner/events`, { withCredentials: true })
    const listener = (ev: MessageEvent<string>) => {
      try {
        handler.current(JSON.parse(ev.data) as LiveEvent)
      } catch {
        /* ignore malformed frame */
      }
    }
    for (const name of OWNER_EVENTS) source.addEventListener(name, listener as EventListener)
    return () => source.close()
  }, [enabled])
}
