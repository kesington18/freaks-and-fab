# Build Progress — freaks-and-fab

- [x] **Slice 1:** Database Models (`models.py`), 40x30mm Thermal QR Sticker Generator, Moniepoint Webhook + `paymentSourceInformation` Offline Auto-Reconciliation API
- [ ] **Slice 2:** React + TypeScript + Dexie.js Offline PWA Scanner & Offline Transfer Fallback UI
- [ ] **Slice 3:** Owner Real-Time Dashboard (Live Transfers, Blind Shift Variance Reports, Inventory & Customer CRM)

## Slice 1 notes
- API is mounted under `/api/v1`: `POST /pos/scan-pack`, `POST /pos/orders/sync`, `POST /pos/qr-batches`, `GET /pos/qr-batches/{id}/pdf`, `POST /shifts/open`, `POST /shifts/blind-close`, `POST /webhooks/moniepoint`.
- Auth is header based (`X-User-Id` + `X-User-Pin`, 5-failure lockout) until a session/token layer is added.
- Pack accountability at blind close: expected packs = count of `PRINTED` packs; `RESERVED` packs are treated as already out of the shop.
- Background poller (`app/main.py`) re-runs reconciliation for `PENDING_SYNC_VERIFICATION` orders every 60s; unmatched orders flip to `UNVERIFIED_DISCREPANCY` after the 10-minute NIP grace window.
- Not in Slice 1: owner-PIN endpoints for voids / discounts / marking packs `SPOILED` (models + `AuditLog` actions exist), Alembic migrations, expense endpoints.
- Verified: `pytest -q` (21 unit tests) and `python -m tests.smoke_integration` (end-to-end against PostgreSQL 16 with a fake Monnify provider). Not yet verified against the live Moniepoint/Monnify sandbox.

## Monnify integration patch (checked against Monnify's docs, Dec 2026)
- Polling now uses `GET /api/v1/transactions/search` (`from`/`to` in Unix ms, `paymentStatus=PAID`); `/api/v2/merchant/transactions/query` is a single-reference lookup and is no longer used for polling.
- Transaction-status and list responses carry the sender in `accountPayments` / `accountDetails` (name only, no NIP `sessionId`); only webhooks carry `paymentSourceInformation.sessionId`. The parser accepts both shapes, so session-id matching works from webhooks only.
- Credits are filtered to the shop's reserved account (`product.type == RESERVED_ACCOUNT`, `product.reference == MONIEPOINT_ACCOUNT_REFERENCE`, destination account number when present).
- Webhooks: signature required (live); sandbox-only unsigned mode (`MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS`) requires API re-verification; every webhook is re-verified via `GET /api/v2/transactions/{reference}` before an order is completed (503 on provider outage so Monnify retries); optional source-IP allow-list (`WEBHOOK_ALLOWED_IPS`).
- Still unverified against a real sandbox payment (simulator blocked, support email sent): the exact shape of search results and whether sandbox webhooks are signed.
