# CLAUDE.md — Core Engineering & Implementation Rules (`freaks-and-fab`)

## Tech Stack
- **Backend:** Python 3.12+, FastAPI, async SQLAlchemy 2.0, Alembic, PostgreSQL, Pydantic v2, `qrcode` + `reportlab` (40x30mm thermal sticker PDF), `httpx`.
- **Frontend:** React 18, TypeScript, Vite, Tailwind CSS, Dexie.js (IndexedDB offline sync), `html5-qrcode`.
- **Payments:** Moniepoint / Monnify static Reserved Virtual Account + HMAC-SHA512 webhook + Transaction Query API (`paymentSourceInformation`) reconciliation.

## Strict Architecture Rules
1. **Serialized Pre-Pack QR Lifecycle:** Unique `QRPack` codes (`PRINTED` -> `RESERVED` -> `SOLD` | `SPOILED`). Never allow a `SOLD` QR code to be scanned again; use `SELECT FOR UPDATE` row locking.
2. **Offline-First PWA (`IndexedDB`):** Write all scans and offline sales to `Dexie.js` immediately and flush via background sync with `client_event_id` idempotency keys.
3. **Payment Lock & Offline Transfer Fallback:**
   - Online `BANK_TRANSFER` orders remain locked in `PENDING_PAYMENT` until `POST /api/v1/webhooks/moniepoint` verifies HMAC signature and exact NGN amount.
   - Offline fallback requires `offline_sender_name` and `offline_transfer_session_id`, saving under `PENDING_SYNC_VERIFICATION` and reconciling against Moniepoint/Monnify `paymentSourceInformation` on reconnect (or flagging `UNVERIFIED_DISCREPANCY` + staff `ShiftSession` variance after the 10-min NIP grace window).
4. **Anti-Theft Guardrails:** Blind Shift Close (staff submit physical cash & remaining pack count before seeing expected totals) and 4-digit Owner Override PIN for voids, discounts, and `SPOILED` packs (`AuditLog`).
5. **Customer Capture (Phase 1):** Optional E.164 `+234` `customer_phone` at checkout upserting `Customers`.
