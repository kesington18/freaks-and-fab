"""End-to-end smoke test against a REAL PostgreSQL + a fake Monnify provider.

    DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/fab_test python -m tests.smoke_integration

WARNING: drops and recreates every table in that database. Never point it at Supabase.
"""

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/fab_test")
os.environ["MONIEPOINT_SECRET_KEY"] = "whsec"
os.environ["MONIEPOINT_API_KEY"] = "key"
os.environ["MONIEPOINT_VIRTUAL_ACCOUNT_NUMBER"] = "5500000001"
os.environ["BCRYPT_ROUNDS"] = "4"
os.environ["PAYMENT_GATEWAY_ENABLED"] = "true"

import httpx  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from app import models as m  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import compute_hmac_sha512, hash_pin  # noqa: E402
from app.services import moniepoint_reconciler as rec  # noqa: E402

FAKE_CREDITS: list[dict] = []
KNOWN: dict[str, dict] = {}  # every credit Monnify "knows", for the transaction-status endpoint


def fake_provider(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/auth/login"):
        return httpx.Response(200, json={"requestSuccessful": True, "responseBody": {"accessToken": "t", "expiresIn": 600}})
    if "/api/v2/transactions/" in request.url.raw_path.decode():
        ref = unquote(request.url.raw_path.decode().rsplit("/", 1)[-1])
        if ref in KNOWN:
            return httpx.Response(200, json={"requestSuccessful": True, "responseBody": KNOWN[ref]})
        return httpx.Response(404, json={"requestSuccessful": False, "responseMessage": "not found"})
    return httpx.Response(200, json={"requestSuccessful": True, "responseBody": {"content": FAKE_CREDITS, "totalPages": 1}})


def credit(ref: str, naira: float, when: datetime, name: str, session: str) -> dict:
    data = {
        "transactionReference": ref, "amountPaid": naira, "paymentStatus": "PAID", "currency": "NGN",
        "paidOn": when.astimezone(timezone(timedelta(hours=1))).strftime("%Y-%m-%d %H:%M:%S.0"),
        "destinationAccountInformation": {"accountNumber": "5500000001"},
        "paymentSourceInformation": [{"accountName": name, "bankCode": "058", "sessionId": session, "amountPaid": naira}],
    }
    KNOWN[ref] = data
    return data


async def count(model, *where) -> int:  # type: ignore[no-untyped-def]
    async with SessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def main() -> None:
    rec._client = rec.MoniepointClient(http=httpx.AsyncClient(base_url="http://fake", transport=httpx.MockTransport(fake_provider)))
    async with engine.begin() as conn:
        await conn.run_sync(m.Base.metadata.drop_all)
        await conn.run_sync(m.Base.metadata.create_all)

    owner_id, staff_id, staff2_id, staff3_id, item_id = (uuid.uuid4() for _ in range(5))
    async with SessionLocal() as db:
        db.add_all([
            m.User(id=owner_id, username="owner", full_name="Owner", role=m.UserRole.OWNER, pin_hash=hash_pin("9999")),
            m.User(id=staff_id, username="ada", full_name="Ada", role=m.UserRole.STAFF, pin_hash=hash_pin("1111")),
            m.User(id=staff2_id, username="bola", full_name="Bola", role=m.UserRole.STAFF, pin_hash=hash_pin("2222")),
            m.User(id=staff3_id, username="carl", full_name="Carl", role=m.UserRole.STAFF, pin_hash=hash_pin("3333")),
            m.MenuItem(id=item_id, code="JOL", name="Jollof Rice & Chicken", price_kobo=150000),
        ])
        await db.commit()

    # audit_logs immutability (DB trigger)
    async with SessionLocal() as db:
        db.add(m.AuditLog(id=uuid.uuid4(), action=m.AuditAction.VOID, severity=m.AuditSeverity.INFO, entity_type="x", entity_id="1"))
        await db.commit()
        try:
            await db.execute(text("UPDATE audit_logs SET entity_id='2'"))
            raise SystemExit("FAIL: audit_logs UPDATE was allowed")
        except DBAPIError:
            await db.rollback()
    print("ok  audit_logs trigger blocks UPDATE")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as c:

        async def login(username: str, pin: str) -> dict[str, str]:
            r = await c.post("/auth/login", json={"username": username, "pin": pin})
            assert r.status_code == 200, r.text
            return {"Authorization": f"Bearer {r.json()['token']}"}

        # ------------------------------------------------------------------ auth
        assert (await c.post("/pos/scan-pack", json={"code": "JOL-20261215-0001"})).status_code == 401  # no token
        assert (await c.post("/pos/scan-pack", json={"code": "JOL-20261215-0001"}, headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await c.post("/auth/login", json={"username": "ghost", "pin": "1111"})).status_code == 401
        assert (await c.post("/auth/login", json={"username": "ada", "pin": "0000"})).status_code == 401
        assert (await c.post("/auth/login", json={"username": "ada", "pin": "12"})).status_code == 422
        H_OWNER = await login("owner", "9999")
        H_ADA = await login("ada", "1111")
        H_BOLA = await login("bola", "2222")
        H_CARL = await login("carl", "3333")
        me = (await c.get("/auth/me", headers=H_ADA)).json()
        assert me["username"] == "ada" and me["role"] == "STAFF", me
        async with SessionLocal() as db:  # only a hash of each token is stored
            assert (await db.execute(select(func.count()).select_from(m.AuthSession))).scalar_one() == 4
            assert all(len(h) == 64 for h in (await db.execute(select(m.AuthSession.token_hash))).scalars())
        # login lockout (DB-backed): 5 wrong PINs lock the account even for the right PIN
        for _ in range(5):
            assert (await c.post("/auth/login", json={"username": "carl", "pin": "0001"})).status_code == 401
        locked = await c.post("/auth/login", json={"username": "carl", "pin": "3333"})
        assert locked.status_code == 429 and "retry-after" in locked.headers, locked.text
        assert await count(m.AuditLog, m.AuditLog.action == m.AuditAction.LOGIN_LOCKED_OUT) == 1
        assert (await c.get("/auth/me", headers=H_CARL)).status_code == 200  # existing session unaffected
        # logout revokes
        H_TMP = await login("ada", "1111")
        assert (await c.post("/auth/logout", headers=H_TMP)).status_code == 204
        assert (await c.get("/auth/me", headers=H_TMP)).status_code == 401
        # expired session
        H_OLD = await login("bola", "2222")
        async with SessionLocal() as db:
            await db.execute(text("UPDATE auth_sessions SET expires_at = now() - interval '1 minute' WHERE id = (SELECT id FROM auth_sessions ORDER BY created_at DESC LIMIT 1)"))
            await db.commit()
        assert (await c.get("/auth/me", headers=H_OLD)).status_code == 401
        print("ok  auth: token login, hashed storage, DB lockout, logout, expiry")

        # ------------------------------------------------------------------ batches
        r = await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 14}, headers=H_OWNER)
        assert r.status_code == 201 and r.content.startswith(b"%PDF"), r.text
        assert (await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 3}, headers=H_ADA)).status_code == 403
        async with SessionLocal() as db:
            codes = (await db.execute(select(m.QRPack.code).order_by(m.QRPack.sequence))).scalars().all()
        assert len(codes) == 14 and len(set(codes)) == 14, codes
        assert (await c.get(f"/pos/qr-batches/{r.headers['X-QR-Batch-Id']}/pdf", headers=H_OWNER)).status_code == 200
        print("ok  batch generation, PDF, reprint, owner-only")

        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 500000}, headers=H_ADA)).status_code == 201
        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 1}, headers=H_ADA)).status_code == 409
        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 0}, headers=H_BOLA)).status_code == 201
        async with SessionLocal() as db:  # shifts "opened" 2h ago so back-dated offline orders belong to them
            await db.execute(text("UPDATE shift_sessions SET opened_at = now() - interval '2 hours'"))
            await db.commit()

        a, b = await asyncio.gather(
            c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_ADA),
            c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_BOLA),
        )
        assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
        assert (await c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_ADA if a.status_code == 200 else H_BOLA)).status_code == 200
        print("ok  concurrent double-scan -> one 200, one 409")

        now = datetime.now(timezone.utc)

        def order(event: str, pack_codes: list[str], method: str, **extra) -> dict:
            return {"client_event_id": event, "payment_method": method, "total_amount_kobo": 150000 * len(pack_codes),
                    "items": [{"pack_code": p} for p in pack_codes], "created_at": (extra.pop("at", now)).isoformat(), **extra}

        async def sync(headers: dict[str, str], *orders: dict) -> list[dict]:
            r = await c.post("/pos/orders/sync", json={"orders": list(orders)}, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()["results"]

        # cash order + duplicate resend
        body = order("evt-cash-0001", [codes[1]], "CASH", customer_phone="0801 234 5678")
        r1 = (await sync(H_ADA, body))[0]
        assert r1["outcome"] == "CREATED" and r1["status"] == "COMPLETED", r1
        cash_order_id = r1["order_id"]
        r2 = (await sync(H_ADA, body))[0]
        assert r2["outcome"] == "DUPLICATE" and r2["status"] == "COMPLETED", r2
        assert (await c.post("/pos/scan-pack", json={"code": codes[1]}, headers=H_BOLA)).status_code == 409  # SOLD
        async with SessionLocal() as db:
            cust = (await db.execute(select(m.Customer))).scalar_one()
            assert (cust.phone_e164, cust.total_orders, cust.total_spent_kobo) == ("+2348012345678", 1, 150000)
        assert await count(m.AuditLog, m.AuditLog.action == m.AuditAction.SOLD_PACK_RESCAN) == 1
        print("ok  cash order, idempotent resend, customer upsert, SOLD rescan audited")

        bad = order("evt-bad-0001", [codes[2]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Ade")
        r = (await sync(H_ADA, bad))[0]
        assert r["outcome"] == "REJECTED" and r["error_code"] == "INVALID_PAYLOAD", r

        FAKE_CREDITS[:] = [credit("MNFY|1", 1500, now, "BELLO ADE JOHN", "090405261215102345123456789012")]
        ok = order("evt-xfer-0001", [codes[2]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Ade Bello", offline_transfer_session_id="789012")
        r = (await sync(H_ADA, ok))[0]
        assert r["outcome"] == "CREATED" and r["status"] == "COMPLETED" and r["reconcile_outcome"] == "RECONCILED", r
        old = now - timedelta(minutes=30)
        FAKE_CREDITS[:] = [credit("MNFY|1", 1500, old, "BELLO ADE JOHN", "090405261215102345123456789012")]
        ok2 = order("evt-xfer-0002", [codes[3]], "BANK_TRANSFER", at=old, is_offline=True, offline_sender_name="Ade Bello", offline_transfer_session_id="789012")
        r = (await sync(H_ADA, ok2))[0]
        assert r["status"] == "UNVERIFIED_DISCREPANCY" and r["reconcile_outcome"] == "FLAGGED_DISCREPANCY", r
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 150000 and shift.has_unverified_transfers
        print("ok  offline transfer: matched+completed, second claim blocked, discrepancy flagged")

        FAKE_CREDITS[:] = []
        pend = order("evt-xfer-0003", [codes[4]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Kemi Ade", offline_transfer_session_id="555555")
        r = (await sync(H_ADA, pend))[0]
        assert r["status"] == "PENDING_SYNC_VERIFICATION" and r["reconcile_outcome"] == "PENDING", r

        evt = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|2", 1500, now, "KEMI ADEWALE", "090405261215102355555555555555")}
        raw = json.dumps(evt).encode()
        assert (await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": "00"})).status_code == 401
        sig = compute_hmac_sha512(raw, "whsec")
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": sig})
        assert w.status_code == 200 and w.json()["status"] == "completed", w.text
        assert (await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": sig})).json()["status"] == "duplicate"
        evt["eventData"] = credit("MNFY|3", 1499.99, now, "KEMI ADEWALE", "1")
        raw = json.dumps(evt).encode()
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": compute_hmac_sha512(raw, "whsec")})
        assert w.json()["status"] == "unmatched", w.text
        evt["eventData"] = credit("MNFY|4", 1500, old, "BELLO ADE", "090405261215102345123456789012")
        raw = json.dumps(evt).encode()
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": compute_hmac_sha512(raw, "whsec")})
        assert w.json()["status"] == "completed", w.text
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 0 and not shift.has_unverified_transfers
        print("ok  webhook: HMAC, dup, unmatched, completes pending, late credit resolves discrepancy")

        # webhook hardening
        forged = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|9", 1500, now, "KEMI ADEWALE", "090405261215102355555555555555")}
        raw_forged = json.dumps(forged).encode()
        assert (await c.post("/webhooks/moniepoint", content=raw_forged)).status_code == 401
        os.environ["MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS"] = "true"; get_settings.cache_clear()
        w = await c.post("/webhooks/moniepoint", content=raw_forged)
        assert w.status_code == 200 and w.json()["status"] in {"unmatched", "completed", "duplicate"}, w.text
        fake = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|FAKE", 1500, now, "KEMI ADEWALE", "1")}
        KNOWN.pop("MNFY|FAKE")
        w = await c.post("/webhooks/moniepoint", content=json.dumps(fake).encode())
        assert w.json() == {"status": "ignored", "reason": "verification_failed"}, w.text
        os.environ.pop("MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS"); get_settings.cache_clear()
        lying = credit("MNFY|LIE", 1500, now, "KEMI ADEWALE", "1")
        KNOWN["MNFY|LIE"] = {**lying, "amountPaid": 15.0}
        raw_lie = json.dumps({"eventType": "SUCCESSFUL_TRANSACTION", "eventData": lying}).encode()
        h_lie = {"monnify-signature": compute_hmac_sha512(raw_lie, "whsec")}
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers=h_lie)).json() == {"status": "ignored", "reason": "verification_failed"}
        os.environ["WEBHOOK_ALLOWED_IPS"] = "10.9.9.9"; get_settings.cache_clear()
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers=h_lie)).status_code == 403
        os.environ["WEBHOOK_ALLOWED_IPS"] = "127.0.0.1"; get_settings.cache_clear()
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers=h_lie)).status_code == 200
        os.environ.pop("WEBHOOK_ALLOWED_IPS"); get_settings.cache_clear()
        print("ok  webhook hardening: unsigned refused, sandbox-unsigned needs API confirmation, mismatched amount refused, IP allow-list")

        # ------------------------------------------------------------------ owner approvals
        pending = order("evt-own-0001", [codes[5]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Chidi Obi", offline_transfer_session_id="424242")
        r = (await sync(H_ADA, pending))[0]
        assert r["status"] == "PENDING_SYNC_VERIFICATION", r
        pending_id = r["order_id"]
        assert (await c.get("/owner/pending-transfers", headers=H_ADA)).status_code == 403
        inbox = (await c.get("/owner/pending-transfers", headers=H_OWNER)).json()
        mine = [t for t in inbox["transfers"] if t["order_id"] == pending_id]
        assert len(mine) == 1 and mine[0]["offline_sender_name"] == "Chidi Obi" and mine[0]["pack_codes"] == [codes[5]], inbox
        assert mine[0]["staff_name"] == "Ada" and inbox["count"] >= 1 and inbox["total_kobo"] >= 150000

        # a pack that is part of an order cannot be spoiled directly
        r = await c.post(f"/owner/packs/{codes[5]}/spoil", json={"owner_pin": "9999", "reason": "dropped"}, headers=H_ADA)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "PACK_IN_ORDER", r.text

        # manual transfer confirmation: owner session + owner PIN, staff cannot
        url = f"/owner/orders/{pending_id}/confirm-transfer"
        assert (await c.post(url, json={"owner_pin": "9999"}, headers=H_ADA)).status_code == 403
        r = await c.post(url, json={"owner_pin": "0000"}, headers=H_OWNER)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "OWNER_PIN_INVALID", r.text
        assert await count(m.AuditLog, m.AuditLog.action == m.AuditAction.OWNER_PIN_FAILED) == 1
        r = await c.post(url, json={"owner_pin": "9999", "note": "seen in GTB app"}, headers=H_OWNER)
        assert r.status_code == 200 and r.json()["status"] == "COMPLETED", r.text
        async with SessionLocal() as db:
            pt = (await db.execute(select(m.PaymentTransaction).where(m.PaymentTransaction.order_id == uuid.UUID(pending_id)))).scalar_one()
            assert pt.verification_source is m.VerificationSource.MANUAL_OWNER and pt.amount_kobo == 150000
            pack = (await db.execute(select(m.QRPack).where(m.QRPack.code == codes[5]))).scalar_one()
            assert pack.status is m.QRPackStatus.SOLD
            audit = (await db.execute(select(m.AuditLog).where(m.AuditLog.action == m.AuditAction.TRANSFER_MANUALLY_CONFIRMED))).scalar_one()
            assert audit.approved_by_owner_id == owner_id and audit.details["note"] == "seen in GTB app"
        assert (await c.post(url, json={"owner_pin": "9999"}, headers=H_OWNER)).status_code == 409  # already paid
        print("ok  owner inbox + manual transfer confirmation (PIN step-up, MANUAL_OWNER payment, audited)")

        # void: unpaid orders only; packs become SPOILED
        r = (await sync(H_ADA, order("evt-own-0002", [codes[6]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Zed Zed", offline_transfer_session_id="999999")))[0]
        void_id = r["order_id"]
        vurl = f"/owner/orders/{void_id}/void"
        assert (await c.post(vurl, json={"owner_pin": "1112", "reason": "customer left"}, headers=H_ADA)).status_code == 403
        r = await c.post(vurl, json={"owner_pin": "9999", "reason": "customer left"}, headers=H_ADA)
        assert r.status_code == 200 and r.json()["status"] == "VOIDED", r.text
        assert (await c.post("/pos/scan-pack", json={"code": codes[6]}, headers=H_BOLA)).json()["detail"]["code"] == "PACK_SPOILED"
        assert (await c.post(vurl, json={"owner_pin": "9999", "reason": "again"}, headers=H_ADA)).status_code == 409
        r = await c.post(f"/owner/orders/{cash_order_id}/void", json={"owner_pin": "9999", "reason": "refund?"}, headers=H_ADA)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "NOT_VOIDABLE", r.text  # completed orders are not voidable
        # voiding a flagged discrepancy rolls the shift counter back
        r = (await sync(H_ADA, order("evt-own-0003", [codes[7]], "BANK_TRANSFER", at=old, is_offline=True, offline_sender_name="Late Payer", offline_transfer_session_id="777777")))[0]
        assert r["status"] == "UNVERIFIED_DISCREPANCY", r
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 150000
        r = await c.post(f"/owner/orders/{r['order_id']}/void", json={"owner_pin": "9999", "reason": "never paid"}, headers=H_ADA)
        assert r.status_code == 200, r.text
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 0 and not shift.has_unverified_transfers
        assert await count(m.AuditLog, m.AuditLog.action == m.AuditAction.VOID, m.AuditLog.approved_by_owner_id == owner_id) == 2
        print("ok  void: owner PIN, packs SPOILED, completed orders refused, shift counter rolled back, audited")

        # spoil: unattached packs only
        r = await c.post(f"/owner/packs/{codes[8]}/spoil", json={"owner_pin": "9999", "reason": "dropped on floor"}, headers=H_ADA)
        assert r.status_code == 200 and r.json()["status"] == "SPOILED", r.text
        assert (await c.post(f"/owner/packs/{codes[8]}/spoil", json={"owner_pin": "9999", "reason": "again"}, headers=H_ADA)).status_code == 409
        assert (await c.post(f"/owner/packs/{codes[1]}/spoil", json={"owner_pin": "9999", "reason": "sold one"}, headers=H_ADA)).status_code == 409
        assert await count(m.AuditLog, m.AuditLog.action == m.AuditAction.PACK_SPOILED) == 1
        print("ok  spoil: owner PIN, only unattached packs, audited")

        # owner-PIN guessing is locked out per cashier
        for _ in range(5):
            r = await c.post(f"/owner/packs/{codes[9]}/spoil", json={"owner_pin": "0001", "reason": "guessing"}, headers=H_CARL)
            assert r.status_code == 403, r.text
        r = await c.post(f"/owner/packs/{codes[9]}/spoil", json={"owner_pin": "9999", "reason": "right pin now"}, headers=H_CARL)
        assert r.status_code == 429 and r.json()["detail"]["code"] == "OVERRIDE_LOCKED", r.text
        print("ok  owner-PIN guessing locks the cashier out")

        # ------------------------------------------------------------------ offline catalogue
        cat = (await c.get("/pos/packs/catalog", headers=H_ADA)).json()
        async with SessionLocal() as db:
            printed = set((await db.execute(select(m.QRPack.code).where(m.QRPack.status == m.QRPackStatus.PRINTED))).scalars())
        got = {p["code"] for p in cat["packs"]}
        assert got == printed and not cat["truncated"] and codes[1] not in got and codes[8] not in got, (got, printed)
        assert all(p["menu_item_name"] == "Jollof Rice & Chicken" and p["price_kobo"] == 150000 for p in cat["packs"])
        print("ok  offline catalogue lists exactly the PRINTED packs")

        # ------------------------------------------------------------------ hardening
        pre = await c.options("/pos/scan-pack", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
        assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "http://localhost:5173", pre.headers
        evil = await c.options("/pos/scan-pack", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
        assert "access-control-allow-origin" not in evil.headers
        h = (await c.get("http://t/healthz")).headers
        assert h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store" and h["x-frame-options"] == "DENY"
        assert (await c.post("/auth/login", content=b"x" * 1_100_000, headers={"Content-Type": "application/json"})).status_code == 413
        print("ok  CORS allow-list, security headers, body-size cap")

        # ------------------------------------------------------------------ gateway switch off
        os.environ["PAYMENT_GATEWAY_ENABLED"] = "false"; get_settings.cache_clear()
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers=h_lie)).status_code == 503
        r = (await sync(H_ADA, order("evt-off-0001", [codes[10]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Manual Case", offline_transfer_session_id="161616")))[0]
        assert r["status"] == "PENDING_SYNC_VERIFICATION" and r["reconcile_outcome"] == "GATEWAY_DISABLED", r
        os.environ["PAYMENT_GATEWAY_ENABLED"] = "true"; get_settings.cache_clear()
        print("ok  gateway off: webhook 503, transfers wait for the owner")

        # offline pack conflict: Bola tries to sell a pack Ada already sold
        r = (await sync(H_BOLA, order("evt-conf-0001", [codes[1]], "CASH")))[0]
        assert r["outcome"] == "REJECTED" and r["error_code"] == "PACK_UNAVAILABLE", r
        print("ok  offline sale of an already-sold pack rejected + audited")

        # ------------------------------------------------------------------ blind close
        async with SessionLocal() as db:
            printed_n = (await db.execute(select(func.count()).select_from(m.QRPack).where(m.QRPack.status == m.QRPackStatus.PRINTED))).scalar_one()
        r = await c.post("/shifts/blind-close", json={"physical_cash_kobo": 600000, "physical_pack_count": printed_n - 1}, headers=H_ADA)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["expected_cash_kobo"] == 500000 + 150000 and out["cash_variance_kobo"] == -50000, out
        assert out["pack_variance"] == -1 and out["has_cash_variance"] and out["has_pack_variance"], out
        assert out["pending_offline_transfer_total_kobo"] == 150000, out  # the gateway-off order
        assert (await c.get("/pos/packs/catalog", headers=H_ADA)).status_code == 401  # sessions end with the shift
        H_ADA2 = await login("ada", "1111")
        assert (await c.post("/shifts/blind-close", json={"physical_cash_kobo": 0, "physical_pack_count": 0}, headers=H_ADA2)).status_code == 404
        print("ok  blind close: variances after blind input, sessions revoked:", out)
    print("\nALL SMOKE CHECKS PASSED")
    await rec.close_moniepoint_client()
    await engine.dispose()


asyncio.run(main())
