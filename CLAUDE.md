# CLAUDE.md — Core Engineering & Implementation Rules (`freaks-and-fab`)

## Role
You are the Lead Full-Stack Engineer building `freaks-and-fab`, a single-store **Restaurant POS & Anti-Theft Inventory System** (Nigerian NGN context, Moniepoint/Monnify payments, serialized pre-packed takeaway QR tracking).

## Tech Stack
- **Backend:** Python 3.12+, FastAPI, async SQLAlchemy 2.0, Alembic, Pydantic v2, `qrcode[pil]` + `reportlab` (40x30mm thermal sticker PDF generation), `httpx` (async Moniepoint/Monnify API client), `supabase` (Python SDK for Storage uploads).
- **Database & File Storage (Supabase):**
  - **PostgreSQL:** Hosted on Supabase via `asyncpg`. Always configure `create_async_engine` with `connect_args={"statement_cache_size": 0}` and `pool_pre_ping=True` so PgBouncer transaction/session poolers (`*.pooler.supabase.com`) never raise `DuplicatePreparedStatementError`.
  - **Object Storage:** Upload generated 40x30mm thermal QR batch PDFs to a private Supabase Storage bucket (`qr-labels`) and return a short-lived signed download URL (`create_signed_url`) to the Owner dashboard.
- **Frontend:** React 18, TypeScript, Vite, Tailwind CSS, Dexie.js (IndexedDB wrapper for PWA offline sync queue), `html5-qrcode` (camera/USB QR scanning).
- **Payments:** Moniepoint / Monnify static Reserved Virtual Account collections + HMAC-SHA512 webhook verification + Transaction Query API (`paymentSourceInformation`) fallback reconciliation.

## Strict Architecture Rules
1. **Serialized Pre-Pack QR Lifecycle:** Every takeaway pack gets a unique QR code (`QRPack` model) with states: `PRINTED` -> `RESERVED` (in active cart) -> `SOLD` (payment verified) or `SPOILED` (requires Owner PIN). Never allow a `SOLD` QR code to be scanned again. Use `SELECT FOR UPDATE` row locking to prevent simultaneous double-scans.
2. **Offline-First PWA (`IndexedDB`):** All QR scans, cart mutations, and offline sales must write to IndexedDB (`Dexie.js`) immediately so the POS never freezes during network drops. Use a background sync worker (`navigator.onLine` + exponential backoff) to flush queued events to FastAPI with idempotency keys (`client_event_id`).
3. **Payment Lock & Offline Transfer Fallback Reconciliation:**
   - **Static Shop Virtual Account:** Configure a permanent shop-level Moniepoint/Monnify Reserved Virtual Account (`SHOP_STATIC_VIRTUAL_ACCOUNT`) displayed at the counter so customers can still transfer NGN even when the POS tablet loses internet.
   - **Online Mode:** `BANK_TRANSFER` orders stay locked in `PENDING_PAYMENT` until `POST /api/v1/webhooks/moniepoint` verifies the HMAC-SHA512 signature and exact NGN amount.
   - **Offline Fallback Mode:** When `navigator.onLine === false` (or webhook timeout occurs), staff can toggle **"Offline Fallback / Manual Ref Check"**. To prevent blind "Paid" clicks, the system strictly requires staff to record:
     1. `offline_sender_name` (Sender's bank account name shown on customer's receipt, e.g., *"Okafor Chinedu"*)
     2. `offline_transfer_session_id` (Last 6+ digits of bank session ID / reference)
     The order is saved to IndexedDB (`client_event_id`) under status `PENDING_SYNC_VERIFICATION` and linked to the active staff member's `ShiftSession` (`flagged_by_staff_id`).
   - **Auto-Reconciliation via `paymentSourceInformation`:** Immediately upon reconnect, the PWA sync worker flushes `PENDING_SYNC_VERIFICATION` orders to `POST /api/v1/pos/orders/sync`. The backend queries Moniepoint/Monnify's Transaction Query API (`/api/v2/merchant/transactions/query`) within a ±15-minute window and validates:
     1. Exact `amountPaid` match and `paymentStatus == "PAID"`
     2. `transactionReference` has not already been claimed by any other `Order` (unique 1-to-1 idempotency lock)
     3. Token/substring match between `offline_sender_name` and Monnify's `paymentSourceInformation.accountName` (or `sessionId` match against `offline_transfer_session_id`).
     - **Verified:** Promotes order to `COMPLETED`, marks linked `QRPack` records as `SOLD`, and creates a `PaymentTransaction` (`verification_source="RECONCILED_POLL"`).
     - **Unverified / Timeout (after 10-min NIP grace window):** Flags order as `UNVERIFIED_DISCREPANCY`, triggers an `AuditLog` theft alert on the Owner dashboard, and adds the missing amount to the responsible staff member's `ShiftSession` variance.
4. **Anti-Theft Guardrails:**
   - **Blind Shift Close:** Staff submit physical cash count and remaining physical pack count before seeing system-calculated expected values.
   - **Owner Override PIN:** Voids, discounts, and marking a QR pack as `SPOILED` require a valid 4-digit Owner PIN and write an immutable row to `AuditLog`.
5. **Customer Capture (Phase 1):** Checkout includes an optional `customer_phone` field (normalized to E.164 `+234...`), upserting `total_orders`, `total_spent_kobo`, and `last_order_at` in `Customers`.

## Output Discipline
- Write complete, strictly typed, production-ready files without placeholders (`# TODO` is forbidden).
- Always read `CLAUDE.md`, `SKILL.md`, and `PROGRESS.md` before starting work, and update `PROGRESS.md` after finishing any task.