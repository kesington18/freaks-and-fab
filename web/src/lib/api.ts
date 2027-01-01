import type {
  BlindCloseResult,
  CatalogPack,
  LoginResponse,
  MenuItem,
  OrderPayload,
  OrderSource,
  PendingPayment,
  RecentOrder,
  ShiftCurrent,
  StaffMember,
  Summary,
  SyncResult,
} from '../types'

// Same-origin by default: in production the API serves the app; in development Vite proxies /api to the API.
export const API_BASE: string = import.meta.env.VITE_API_URL ?? '/api/v1'

/** The server answered with an error status. */
export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string | undefined,
    message: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

/** The request never got an answer (offline, DNS, timeout). Callers keep the data and retry later. */
export class NetworkError extends Error {
  constructor(message = 'No connection') {
    super(message)
    this.name = 'NetworkError'
  }
}

export const UNAUTHORIZED_EVENT = 'fab:unauthorized'

interface Options {
  timeoutMs?: number
  /** Do not treat a 401 as "session expired" (used by login itself). */
  quiet401?: boolean
}

function messageFrom(detail: unknown, fallback: string): { code?: string; message: string } {
  if (typeof detail === 'string') return { message: detail }
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    const d = detail as { code?: string; message?: string }
    return { code: d.code, message: d.message ?? fallback }
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { loc?: unknown[]; msg?: string }
    const where = (first.loc ?? []).filter((p) => p !== 'body').join('.')
    return { message: where ? `${where}: ${first.msg ?? 'invalid'}` : (first.msg ?? fallback) }
  }
  return { message: fallback }
}

async function send(method: string, path: string, body?: unknown, opts: Options = {}): Promise<Response> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? 15000)
  let res: Response
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      credentials: 'include', // the session lives in an HttpOnly cookie
      headers: {
        'X-Requested-With': 'fab-pwa', // required by the server for cookie-authenticated writes
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    })
  } catch {
    throw new NetworkError()
  } finally {
    clearTimeout(timer)
  }
  if (!res.ok) {
    let detail: unknown
    try {
      detail = ((await res.json()) as { detail?: unknown }).detail
    } catch {
      detail = undefined
    }
    const { code, message } = messageFrom(detail, `Request failed (${res.status})`)
    if (res.status === 401 && !opts.quiet401) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT))
    throw new ApiError(res.status, code, message)
  }
  return res
}

async function json<T>(method: string, path: string, body?: unknown, opts?: Options): Promise<T> {
  const res = await send(method, path, body, opts)
  return (await res.json()) as T
}

export const api = {
  // ---- session
  login: (username: string, pin: string) =>
    json<LoginResponse>('POST', '/auth/login', { username, pin, device_label: navigator.userAgent.slice(0, 100) }, { quiet401: true }),
  logout: async () => {
    await send('POST', '/auth/logout', undefined, { quiet401: true })
  },
  me: () => json<{ user_id: string; username: string; full_name: string; role: LoginResponse['role'] }>('GET', '/auth/me', undefined, { quiet401: true }),

  // ---- staff till
  currentShift: () => json<ShiftCurrent>('GET', '/shifts/current'),
  openShift: () => json<{ shift_id: string; opened_at: string; opening_cash_kobo: number }>('POST', '/shifts/open', {}),
  openingFloat: () => json<{ opening_float_kobo: number }>('GET', '/shifts/opening-float'),
  blindClose: (physicalCashKobo: number, physicalPackCount: number, notes?: string) =>
    json<BlindCloseResult>('POST', '/shifts/blind-close', { physical_cash_kobo: physicalCashKobo, physical_pack_count: physicalPackCount, notes: notes || null }),
  catalog: () => json<{ generated_at: string; truncated: boolean; packs: CatalogPack[] }>('GET', '/pos/packs/catalog'),
  orderSources: () => json<OrderSource[]>('GET', '/pos/order-sources'),
  addOrderSource: (name: string) => json<OrderSource>('POST', '/pos/order-sources', { name }),
  scanPack: (code: string) =>
    json<{ code: string; menu_item_id: string; menu_item_name: string; price_kobo: number }>('POST', '/pos/scan-pack', { code }, { timeoutMs: 4000 }),
  syncOrders: (orders: OrderPayload[]) => json<{ results: SyncResult[] }>('POST', '/pos/orders/sync', { orders }, { timeoutMs: 30000 }),

  // ---- owner
  summary: () => json<Summary>('GET', '/owner/summary'),
  recentOrders: (source?: string, status?: string) => {
    const q = new URLSearchParams({ limit: '60' })
    if (source) q.set('source', source)
    if (status) q.set('status', status)
    return json<RecentOrder[]>('GET', `/owner/orders/recent?${q}`)
  },
  pendingPayments: () => json<{ count: number; total_kobo: number; payments: PendingPayment[] }>('GET', '/owner/pending-payments'),
  confirmPayment: (orderId: string, ownerPin: string, note?: string) =>
    json<{ status: string }>('POST', `/owner/orders/${orderId}/confirm-payment`, { owner_pin: ownerPin, note: note || null }),
  voidOrder: (orderId: string, ownerPin: string, reason: string, returnToShelf: boolean) =>
    json<{ status: string }>('POST', `/owner/orders/${orderId}/void`, { owner_pin: ownerPin, reason, return_to_shelf: returnToShelf }),
  spoilPack: (code: string, ownerPin: string, reason: string) =>
    json<{ status: string }>('POST', `/owner/packs/${encodeURIComponent(code)}/spoil`, { owner_pin: ownerPin, reason }),
  createBatch: async (menuItemId: string, quantity: number): Promise<Blob> => {
    const res = await send('POST', '/pos/qr-batches', { menu_item_id: menuItemId, quantity }, { timeoutMs: 60000 })
    return res.blob()
  },
  getSettings: () => json<{ opening_float_kobo: number }>('GET', '/owner/settings'),
  setOpeningFloat: (kobo: number, ownerPin: string) => json<{ opening_float_kobo: number }>('POST', '/owner/settings', { opening_float_kobo: kobo, owner_pin: ownerPin }),
  startCredentialReset: (change: 'PIN' | 'USERNAME', ownerPin: string) =>
    json<{ code: string; expires_in_seconds: number }>('POST', '/owner/credential-reset', { change, owner_pin: ownerPin }),
  menuItemsAll: () => json<MenuItem[]>('GET', '/owner/menu-items'),
  createMenuItem: (code: string, name: string, priceKobo: number) => json<MenuItem>('POST', '/owner/menu-items', { code, name, price_kobo: priceKobo }),
  updateMenuItem: (id: string, patch: { name?: string; price_kobo?: number; is_active?: boolean }) => json<MenuItem>('POST', `/owner/menu-items/${id}`, patch),
  sourcesAll: () => json<OrderSource[]>('GET', '/owner/order-sources'),
  setSourceActive: (code: string, active: boolean) => json<OrderSource>('POST', `/owner/order-sources/${code}/active`, { active }),
  staffList: () => json<StaffMember[]>('GET', '/owner/staff'),
  createStaff: (username: string, fullName: string, pin: string, ownerPin: string) =>
    json<StaffMember>('POST', '/owner/staff', { username, full_name: fullName, pin, owner_pin: ownerPin }),
  resetStaffPin: (id: string, newPin: string, ownerPin: string) => json<StaffMember>('POST', `/owner/staff/${id}/reset-pin`, { new_pin: newPin, owner_pin: ownerPin }),
  setStaffActive: (id: string, active: boolean, ownerPin: string) => json<StaffMember>('POST', `/owner/staff/${id}/active`, { active, owner_pin: ownerPin }),
}
