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

### Rules added in Slice 1.5 (security hardening, owner approvals, gateway off)
6. **Authentication & Sessions:** There are no PIN headers on normal requests. `POST /api/v1/auth/login` (`username` + 4-digit `pin`) sets an **HttpOnly, SameSite=Strict `fab_session` cookie** (the PWA never touches the token; no localStorage) and, outside production only, also returns the token in the body for tooling (`Authorization: Bearer`). Cookie-authenticated writes must send `X-Requested-With: fab-pwa` and an allow-listed `Origin` (CSRF). Only the SHA-256 of the token is stored in `auth_sessions`. A cashier has ONE live login: signing in elsewhere ends the other session. Tokens expire after `SESSION_TTL_HOURS` and are revoked on `POST /api/v1/auth/logout` and at **blind shift close**. The PWA must never store a PIN, only the token. Wrong PINs lock the account (`users.failed_pin_attempts` / `locked_until`, DB-backed) after `PIN_MAX_FAILURES`; a lockout writes a `LOGIN_LOCKED_OUT` audit row.
7. **Owner-PIN Actions (step-up, `/api/v1/owner/...`):** every action re-verifies an owner PIN typed at that moment (`services/overrides.verify_owner_override`). A cashier needs the PIN of any active owner; an owner session must re-enter their own PIN. Wrong owner PINs are counted on the acting user (`override_failed_attempts` / `override_locked_until`) and write a HIGH `OWNER_PIN_FAILED` audit row. Every successful action writes an `AuditLog` row with `approved_by_owner_id`.
   - `POST /owner/packs/{code}/spoil` — only packs that belong to no order (`PRINTED`, or abandoned `RESERVED`) become `SPOILED`.
   - `POST /owner/orders/{id}/void` — **unpaid** orders only (`PENDING_PAYMENT`, `PENDING_SYNC_VERIFICATION`, `UNVERIFIED_DISCREPANCY`) become `VOIDED`. Their packs become `SPOILED`, unless the owner passes `return_to_shelf=true` (the food is still sealed in the shop): then the packs go back to `PRINTED`, the order lines are marked `released_at`, and the packs can be sold again. A flagged order also rolls back the shift's unverified total. Completed orders need a future refund flow.
   - `POST /owner/orders/{id}/confirm-payment` — **owner session required**, plus the owner's PIN. For unpaid **card (POS)** and **bank-transfer** orders once the owner has seen the alert / bank credit. Creates a `PaymentTransaction` with `verification_source="MANUAL_OWNER"`, completes the order and writes a `TRANSFER_MANUALLY_CONFIRMED` audit row.
   - `GET /owner/pending-payments` — the owner's inbox of unpaid card and transfer orders (customer/sender name, references, cashier, age, pack codes).
   - `GET /owner/orders/recent` (filter by `source` / `status`), `GET /owner/summary?day=` (completed sales by payment method and by order source) and `GET /owner/events` (Server-Sent Events: `order_created`, `order_updated`, `order_voided`, `pack_spoiled`; open it with `EventSource(..., {withCredentials: true})`).
8. **Payment Gateway Switch:** `PAYMENT_GATEWAY_ENABLED=false` (the default until Monnify is live) means no reconciliation poller, `POST /webhooks/moniepoint` answers 503, and bank-transfer orders stay pending (sync reports `reconcile_outcome="GATEWAY_DISABLED"`) until the owner confirms or voids them. Cash and card are unaffected. Set it to `true` once the gateway is configured; the Monnify code paths stay intact.
9. **Backend Hardening:** CORS allow-list (`CORS_ALLOWED_ORIGINS`, no cookies), `Cache-Control: no-store` + `nosniff` + `X-Frame-Options: DENY` on every response, `/docs` disabled when `ENVIRONMENT=production`, request-body cap (`MAX_REQUEST_BODY_BYTES`), optional `ALLOWED_HOSTS`, Supabase row-level security enabled on every table. `GET /api/v1/pos/packs/catalog` gives the tablet its offline pack list; offline sale conflicts are settled at sync by the pack row locks.

### Rules added in Slice 1.6 (order sources, payment proof, owner visibility)
10. **Order source & payment method:** every order has an `order_source` (`WALK_IN`, `PHONE_ORDER`, `OWN_DELIVERY`, `CHOWDECK`, `GLOVO`, `BOLT_FOOD`, `JUMIA_FOOD`, `OTHER_APP`). Delivery-app sources must use `payment_method=PLATFORM` (the platform pays the shop later) and carry the app's own order number in `external_order_ref`; they complete immediately and show in the owner feed and summary. `CASH` completes immediately. `POS_CARD` requires `payment_reference` (the terminal approval code) and waits for the owner. `BANK_TRANSFER` requires `offline_sender_name` (the sender's account name, online or offline); `offline_transfer_session_id` is optional (many receipts only show a transaction reference). With the gateway off, card and transfer orders are settled only by owner confirmation.
11. **Customer capture:** `customer_name` and `customer_phone` are both optional. A name alone stays on the order (walk-in); a phone (normalized to `+234...`) creates/updates the `Customers` row, never overwriting an existing name. Marketing consent for discounts/WhatsApp is to be agreed with the owner before it is used.
12. **Owner alerts:** order events go to the live stream; Telegram messages (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_CHAT_ID`) are sent for card/transfer orders waiting for confirmation, unverified-transfer flags, voids, spoils and owner-PIN lockouts, never for plain cash sales. The live stream is in-process: run ONE uvicorn worker.

## Output Discipline
- Write complete, strictly typed, production-ready files without placeholders (`# TODO` is forbidden).
- Always read `CLAUDE.md`, `SKILL.md`, and `PROGRESS.md` before starting work, and update `PROGRESS.md` after finishing any task.
