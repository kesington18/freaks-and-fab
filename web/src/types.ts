export type Role = 'OWNER' | 'STAFF'
export interface User {
  id: string
  username: string
  fullName: string
  role: Role
}

export type PaymentMethod = 'CASH' | 'POS_CARD' | 'BANK_TRANSFER' | 'PLATFORM'
export type OrderStatus =
  | 'PENDING_PAYMENT'
  | 'PENDING_SYNC_VERIFICATION'
  | 'COMPLETED'
  | 'UNVERIFIED_DISCREPANCY'
  | 'VOIDED'

export interface OrderSource {
  code: string
  name: string
  is_platform: boolean
  is_active: boolean
}

export interface CatalogPack {
  code: string
  menu_item_id: string
  menu_item_name: string
  price_kobo: number
}

export interface OrderPayload {
  client_event_id: string
  payment_method: PaymentMethod
  total_amount_kobo: number
  items: { pack_code: string }[]
  created_at: string
  is_offline: boolean
  order_source: string
  customer_name?: string
  customer_phone?: string
  offline_sender_name?: string
  offline_transfer_session_id?: string
  payment_reference?: string
  external_order_ref?: string
}

export interface SyncResult {
  client_event_id: string | null
  outcome: 'CREATED' | 'DUPLICATE' | 'REJECTED'
  order_id: string | null
  status: OrderStatus | null
  reconcile_outcome: string | null
  error_code: string | null
  detail: string | null
  warnings: string[]
}

export interface ShiftCurrent {
  shift_id: string
  opened_at: string
  opening_cash_kobo: number
}

export interface BlindCloseResult {
  shift_id: string
  closed_at: string
  expected_cash_kobo: number
  physical_cash_kobo: number
  cash_variance_kobo: number
  expected_pack_count: number
  physical_pack_count: number
  pack_variance: number
  unverified_offline_transfer_total_kobo: number
  pending_offline_transfer_total_kobo: number
  has_cash_variance: boolean
  has_pack_variance: boolean
  has_unverified_transfers: boolean
}

export interface PendingPayment {
  order_id: string
  status: OrderStatus
  payment_method: PaymentMethod
  order_source: string
  total_amount_kobo: number
  staff_name: string
  is_offline: boolean
  customer_name: string | null
  offline_sender_name: string | null
  offline_transfer_session_id: string | null
  payment_reference: string | null
  external_order_ref: string | null
  created_at: string
  age_minutes: number
  pack_codes: string[]
}

export interface RecentOrder {
  order_id: string
  created_at: string
  status: OrderStatus
  payment_method: PaymentMethod
  order_source: string
  total_amount_kobo: number
  staff_name: string
  customer_name: string | null
  customer_phone: string | null
  offline_sender_name: string | null
  payment_reference: string | null
  external_order_ref: string | null
  pack_codes: string[]
}

export interface Summary {
  day: string
  completed_orders: number
  completed_total_kobo: number
  pending_orders: number
  pending_total_kobo: number
  voided_orders: number
  by_method: Record<string, number>
  by_source: Record<string, number>
}

export interface MenuItem {
  id: string
  code: string
  name: string
  price_kobo: number
  is_active: boolean
}

export interface StaffMember {
  id: string
  username: string
  full_name: string
  role: Role
  is_active: boolean
  locked: boolean
}

export interface LoginResponse {
  user_id: string
  username: string
  full_name: string
  role: Role
}
