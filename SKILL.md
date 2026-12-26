---
name: food-pos-builder
description: Builds and verifies features for freaks-and-fab while enforcing serialized QR pack rules, offline IndexedDB sync, and Moniepoint reconciliation locks.
---

# Anti-Theft Restaurant POS Engineering Checklist
1. Always read `CLAUDE.md` and `PROGRESS.md` before writing or editing code.
2. Enforce `QRPack` states (`PRINTED` -> `RESERVED` -> `SOLD` | `SPOILED`) with `SELECT FOR UPDATE` row locking.
3. Enforce offline IndexedDB (`Dexie.js`) queueing with `client_event_id` idempotency keys.
4. Require `offline_sender_name` and `offline_transfer_session_id` for offline bank transfers, reconciling against Moniepoint/Monnify `paymentSourceInformation`.
5. Update `PROGRESS.md` and project memory after completing any task.
6. Never reintroduce PIN headers: requests use the bearer token from `/auth/login`; the PWA never stores a PIN.
7. Every owner-PIN action goes through `verify_owner_override` and writes an `AuditLog` row with `approved_by_owner_id`; never skip the audit row.
8. With `PAYMENT_GATEWAY_ENABLED=false`, bank transfers are settled only by owner-PIN confirmation; never auto-complete them.
9. Orders carry an `order_source`; delivery-app orders are `PLATFORM` payments with the app's order number. Card and transfer orders wait for owner confirmation when the gateway is off.
10. Session tokens live only in the HttpOnly cookie; never store a token or PIN in localStorage/IndexedDB.
11. Keep the offline contract in `web/`: save to IndexedDB before confirming, send only under the cashier who made the sale, never reserve packs at scan time, block shift close while sales are unsent.
