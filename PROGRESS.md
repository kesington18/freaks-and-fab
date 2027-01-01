# Build Progress — freaks-and-fab

- [x] **Slice 1:** Database Models (`models.py`), 40x30mm Thermal QR Sticker Generator, Moniepoint Webhook + `paymentSourceInformation` Offline Auto-Reconciliation API
- [x] **Slice 1.5:** Security hardening (token sessions, DB lockouts, CORS, headers), owner-PIN approvals (spoil / void / manual transfer confirmation), offline pack catalogue, payment-gateway switch
- [x] **Slice 1.6:** MVP backend: order sources (walk-in / delivery apps), customer name + phone, card and transfer owner-confirmation queue, return-to-shelf voids, HttpOnly-cookie sessions, one login per cashier, live owner feed, Telegram alerts
- [x] **Slice 1.7:** Delivery apps managed in the shop (`order_sources` table), owner admin for menu items and staff, `GET /shifts/current`
- [x] **Slice 1.8:** Opening cash is now the owner's till float (set in Setup with the owner PIN, audited); the cashier no longer types it
- [x] **Slice 1.9:** Owner Telegram bot (today / pending / recent commands; username and PIN change with a code made in the app); the app always opens on the dashboard
- [x] **Slice 2 (first cut):** React + TypeScript + Dexie.js offline PWA: cashier till (shift, scan, cart, card/transfer/app payments, offline queue, blind close) and owner screens (today + live feed, inbox, orders, labels, setup). **Not yet tried on a real tablet/camera.**
- [ ] **Slice 3:** Owner Real-Time Dashboard (Live Transfers, Blind Shift Variance Reports, Inventory & Customer CRM)

## Slice 1 notes
- API is mounted under `/api/v1`: `POST /pos/scan-pack`, `POST /pos/orders/sync`, `POST /pos/qr-batches`, `GET /pos/qr-batches/{id}/pdf`, `POST /shifts/open`, `POST /shifts/blind-close`, `POST /webhooks/moniepoint`.
- Auth: superseded in Slice 1.5 by bearer-token sessions (see below).
- Pack accountability at blind close: expected packs = count of `PRINTED` packs; `RESERVED` packs are treated as already out of the shop.
- Background poller (`app/main.py`) re-runs reconciliation for `PENDING_SYNC_VERIFICATION` orders every 60s; unmatched orders flip to `UNVERIFIED_DISCREPANCY` after the 10-minute NIP grace window.
- Not in Slice 1 (done in 1.5): owner-PIN endpoints. Still open: discounts, refunds of completed orders, Alembic migrations, expense endpoints.
- Verified: `pytest -q` (21 unit tests) and `python -m tests.smoke_integration` (end-to-end against PostgreSQL 16 with a fake Monnify provider). Not yet verified against the live Moniepoint/Monnify sandbox.

## Monnify integration patch (checked against Monnify's docs, Dec 2026)
- Polling now uses `GET /api/v1/transactions/search` (`from`/`to` in Unix ms, `paymentStatus=PAID`); `/api/v2/merchant/transactions/query` is a single-reference lookup and is no longer used for polling.
- Transaction-status and list responses carry the sender in `accountPayments` / `accountDetails` (name only, no NIP `sessionId`); only webhooks carry `paymentSourceInformation.sessionId`. The parser accepts both shapes, so session-id matching works from webhooks only.
- Credits are filtered to the shop's reserved account (`product.type == RESERVED_ACCOUNT`, `product.reference == MONIEPOINT_ACCOUNT_REFERENCE`, destination account number when present).
- Webhooks: signature required (live); sandbox-only unsigned mode (`MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS`) requires API re-verification; every webhook is re-verified via `GET /api/v2/transactions/{reference}` before an order is completed (503 on provider outage so Monnify retries); optional source-IP allow-list (`WEBHOOK_ALLOWED_IPS`).
- Still unverified against a real sandbox payment (simulator blocked, support email sent): the exact shape of search results and whether sandbox webhooks are signed.

## Slice 1.5 notes (security hardening + owner approvals)
- **Existing database?** Run `python -m scripts.migrate_slice_1_5` once (adds lockout columns to `users`, creates `auth_sessions`, enables RLS on it). Fresh databases get everything from `scripts.bootstrap_dev`.
- Auth: `POST /api/v1/auth/login` (`username` + `pin`) -> bearer token; `/auth/me`, `/auth/logout`. Sessions last `SESSION_TTL_HOURS` (12) and are revoked at blind shift close. Failed logins lock the account in the database.
- Owner approvals under `/api/v1/owner`: `GET /pending-transfers`, `POST /orders/{id}/confirm-transfer` (owner session + PIN), `POST /orders/{id}/void`, `POST /packs/{code}/spoil`. New `OrderStatus.VOIDED`, `VerificationSource.MANUAL_OWNER`; audit actions `OWNER_PIN_FAILED`, `TRANSFER_MANUALLY_CONFIRMED`, `LOGIN_LOCKED_OUT`.
- `GET /api/v1/pos/packs/catalog` — PRINTED packs for the tablet's offline cache (max 5000, `truncated` flag).
- `PAYMENT_GATEWAY_ENABLED=false` (default): no poller, webhook 503, transfers wait for owner confirmation. Flip to `true` when Monnify goes live.
- Hardening: CORS allow-list, `no-store`/`nosniff`/`X-Frame-Options`, `/docs` off in production, 1 MB body cap, optional host allow-list.
- Verified: `pytest -q` (24 unit tests) and `python -m tests.smoke_integration` (17 end-to-end checks against PostgreSQL 16, including the migration of an old-schema database).
- Not yet done: notifications to the owner (email / push) — the pending-transfers list is the source of truth until Slice 3; a receipt-photo upload for transfers; per-IP login rate limiting at the proxy.

## Slice 1.6 notes (MVP backend)
- **Existing database?** Run `python -m scripts.migrate_slice_1_6` once (after `migrate_slice_1_5`). Safe to run twice.
- Orders: `order_source`, `external_order_ref`, `customer_name`, `payment_reference`; new `PaymentMethod.PLATFORM` for delivery apps. Rules are in `CLAUDE.md` rule 10 and enforced by `OrderSyncIn` and database check constraints.
- Card (POS) and bank-transfer orders wait in `GET /owner/pending-payments`; the owner settles them with `POST /owner/orders/{id}/confirm-payment` (owner session + PIN). Cash and delivery-app orders complete immediately and appear in the owner feed.
- Bank transfers need only the sender name; the session id is optional (receipts often show a transaction reference instead).
- Void can `return_to_shelf` (owner PIN, audited) so sealed food is not written off; `order_items.released_at` frees the pack for a new sale.
- Auth: `fab_session` HttpOnly + SameSite=Strict cookie (PWA), `X-Requested-With: fab-pwa` + allow-listed Origin on cookie writes; token in the body only outside production; one live login per cashier (`SINGLE_SESSION_PER_USER`).
- Owner feed: `GET /owner/events` (SSE), `/owner/orders/recent`, `/owner/summary`; Telegram alerts via `TELEGRAM_BOT_TOKEN` + `TELEGRAM_OWNER_CHAT_ID` (`python -m scripts.telegram_chat_id` finds the chat id).
- Verified: `pytest -q` (25 unit tests) and `python -m tests.smoke_integration` (20 end-to-end checks against PostgreSQL 16, plus a migration run on a Slice 1.5 database).
- Deferred on purpose: ingredient inventory, device/IP binding of staff, the payment gateway (switch is off), email/push notifications, receipt photos, refunds and discounts, multi-worker live feed.

## Slice 1.7 notes
- **Existing database?** Run `python -m scripts.migrate_slice_1_7` once (after `migrate_slice_1_6`). It creates `order_sources`, seeds the defaults, and links `orders.order_source` to it.
- Staff/owner add delivery apps with `POST /pos/order-sources`; the owner can switch any source off. Walk-in and phone orders cannot be switched off.
- Owner admin: `GET/POST /owner/menu-items`, `GET/POST /owner/staff` (+ `/reset-pin`, `/active`), all PIN-protected where they touch accounts.

## Slice 2 notes (web/)
- See `web/README.md`. Verified: 14 unit tests (offline queue, money, API client), `tsc` + production build with service worker, and 7 live checks (`web/e2e`) of the app's own API/queue code against the real backend and PostgreSQL.
- Known limits: nobody has tried the camera scanner, install-to-home-screen or the live feed (SSE) in a real browser yet; no screen to reprint an old batch (the API supports it); no ingredient inventory; no refunds/discounts; login and shift opening need the internet.

## Slice 1.8 notes
- **Existing database?** Run `python -m scripts.migrate_slice_1_8` once (after `migrate_slice_1_7`). It creates `shop_settings` and enables RLS on it.
- `POST /shifts/open` ignores any amount sent by the client. Owner sets the float with `POST /owner/settings` (owner PIN); the till reads it from `GET /shifts/opening-float`. The default float is 0 until the owner sets it.

## Slice 1.9 notes
- No database migration. Needs `TELEGRAM_BOT_TOKEN` and `TELEGRAM_OWNER_CHAT_ID` in `.env` (`python -m scripts.telegram_chat_id` finds the chat id after you press Start in the bot).
- Run only ONE copy of the API per bot token (a second one makes Telegram answer 409). Use a separate bot token for local testing.
- Telegram is not end-to-end encrypted for bots: the bot deletes the PIN messages, but treat the owner's Telegram account as sensitive. Forgotten PIN with no app session: `python -m scripts.reset_pins`.
- Still to do: sales history with CSV/PDF download (deferred).
