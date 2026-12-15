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
