# Build Progress — freaks-and-fab

- [x] **Slice 1:** Database Models (`models.py`), 40x30mm Thermal QR Sticker Generator, Moniepoint Webhook + `paymentSourceInformation` Offline Auto-Reconciliation API
- [ ] **Slice 2:** React + TypeScript + Dexie.js Offline PWA Scanner & Offline Transfer Fallback UI
- [ ] **Slice 3:** Owner Real-Time Dashboard (Live Transfers, Blind Shift Variance Reports, Inventory & Customer CRM)

## Slice 1 notes
- Database configuration requires `DATABASE_URL`; the repository `.env` takes precedence over process environment variables when both define it.
- API is mounted under `/api/v1`: `POST /pos/scan-pack`, `POST /pos/orders/sync`, `POST /pos/qr-batches`, `GET /pos/qr-batches/{id}/pdf`, `POST /shifts/open`, `POST /shifts/blind-close`, `POST /webhooks/moniepoint`.
- Auth is header based (`X-User-Id` + `X-User-Pin`, 5-failure lockout) until a session/token layer is added.
- Pack accountability at blind close: expected packs = count of `PRINTED` packs; `RESERVED` packs are treated as already out of the shop.
- Background poller (`app/main.py`) re-runs reconciliation for `PENDING_SYNC_VERIFICATION` orders every 60s; unmatched orders flip to `UNVERIFIED_DISCREPANCY` after the 10-minute NIP grace window.
- Not in Slice 1: owner-PIN endpoints for voids / discounts / marking packs `SPOILED` (models + `AuditLog` actions exist), Alembic migrations, expense endpoints.
- Verified: `pytest -q` (21 unit tests) and `python -m tests.smoke_integration` (end-to-end against PostgreSQL 16 with a fake Monnify provider). Not yet verified against the live Moniepoint/Monnify sandbox.
