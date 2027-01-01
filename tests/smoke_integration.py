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

import pathlib, tempfile  # noqa: E402

_dist = pathlib.Path(tempfile.mkdtemp()) / "dist"
(_dist / "assets").mkdir(parents=True)
(_dist / "index.html").write_text("<html>FAB-APP</html>")
(_dist / "sw.js").write_text("// service worker")
(_dist / "assets" / "app-abc123.js").write_text("console.log(1)")
(_dist.parent / "secret.txt").write_text("TOP-SECRET")
os.environ["WEB_DIST_DIR"] = str(_dist)

import httpx  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from app import models as m  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import compute_hmac_sha512, hash_pin  # noqa: E402
from app.services import moniepoint_reconciler as rec  # noqa: E402
from app.services.sources import ensure_default_sources  # noqa: E402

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

    owner_id, staff_id, staff2_id, staff3_id, staff4_id, item_id = (uuid.uuid4() for _ in range(6))
    async with SessionLocal() as db:
        db.add_all([
            m.User(id=owner_id, username="owner", full_name="Owner", role=m.UserRole.OWNER, pin_hash=hash_pin("9999")),
            m.User(id=staff_id, username="ada", full_name="Ada", role=m.UserRole.STAFF, pin_hash=hash_pin("1111")),
            m.User(id=staff2_id, username="bola", full_name="Bola", role=m.UserRole.STAFF, pin_hash=hash_pin("2222")),
            m.User(id=staff3_id, username="carl", full_name="Carl", role=m.UserRole.STAFF, pin_hash=hash_pin("3333")),
            m.User(id=staff4_id, username="dina", full_name="Dina", role=m.UserRole.STAFF, pin_hash=hash_pin("4444")),
            m.MenuItem(id=item_id, code="JOL", name="Jollof Rice & Chicken", price_kobo=150000),
        ])
        await ensure_default_sources(db)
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
            c.cookies.clear()  # use the bearer token; the cookie path is tested separately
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
        # one live login per cashier: signing in again ends the first session
        H_ADA_OLD, H_ADA = H_ADA, await login("ada", "1111")
        assert (await c.get("/auth/me", headers=H_ADA_OLD)).status_code == 401
        assert (await c.get("/auth/me", headers=H_ADA)).status_code == 200
        # logout revokes
        H_TMP = await login("dina", "4444")
        assert (await c.post("/auth/logout", headers=H_TMP)).status_code == 204
        assert (await c.get("/auth/me", headers=H_TMP)).status_code == 401
        # expired session
        H_OLD = await login("dina", "4444")
        async with SessionLocal() as db:
            await db.execute(text("UPDATE auth_sessions SET expires_at = now() - interval '1 minute' WHERE id = (SELECT id FROM auth_sessions ORDER BY created_at DESC LIMIT 1)"))
            await db.commit()
        assert (await c.get("/auth/me", headers=H_OLD)).status_code == 401
        print("ok  auth: token login, hashed storage, DB lockout, logout, expiry")

        # ------------------------------------------------------------------ batches
        r = await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 24}, headers=H_OWNER)
        assert r.status_code == 201 and r.content.startswith(b"%PDF"), r.text
        assert (await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 3}, headers=H_ADA)).status_code == 403
        async with SessionLocal() as db:
            codes = (await db.execute(select(m.QRPack.code).order_by(m.QRPack.sequence))).scalars().all()
        assert len(codes) == 24 and len(set(codes)) == 24, codes
        assert (await c.get(f"/pos/qr-batches/{r.headers['X-QR-Batch-Id']}/pdf", headers=H_OWNER)).status_code == 200
        print("ok  batch generation, PDF, reprint, owner-only")

        # the opening cash is the owner's till float; a cashier cannot type their own
        assert (await c.get("/owner/settings", headers=H_ADA)).status_code == 403
        assert (await c.post("/owner/settings", json={"opening_float_kobo": 500000, "owner_pin": "9999"}, headers=H_ADA)).status_code == 403
        assert (await c.post("/owner/settings", json={"opening_float_kobo": 500000, "owner_pin": "9999"}, headers=H_OWNER)).json() == {"opening_float_kobo": 500000}
        assert (await c.get("/shifts/opening-float", headers=H_ADA)).json() == {"opening_float_kobo": 500000}
        async with SessionLocal() as db:
            fl = (await db.execute(select(m.AuditLog).where(m.AuditLog.action == m.AuditAction.SETTINGS_CHANGED))).scalar_one()
            assert fl.approved_by_owner_id == owner_id and fl.details["opening_float_kobo"] == {"before": 0, "after": 500000}
        r = await c.post("/shifts/open", json={"opening_cash_kobo": 1}, headers=H_ADA)  # a client-supplied amount is ignored
        assert r.status_code == 201 and r.json()["opening_cash_kobo"] == 500000, r.text
        assert (await c.post("/shifts/open", json={}, headers=H_ADA)).status_code == 409
        assert (await c.post("/shifts/open", headers=H_BOLA)).status_code == 201  # no body needed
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

        bad = order("evt-bad-0001", [codes[2]], "BANK_TRANSFER", is_offline=True)  # no sender name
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
        assert (await c.get("/owner/pending-payments", headers=H_ADA)).status_code == 403
        inbox = (await c.get("/owner/pending-payments", headers=H_OWNER)).json()
        mine = [t for t in inbox["payments"] if t["order_id"] == pending_id]
        assert len(mine) == 1 and mine[0]["offline_sender_name"] == "Chidi Obi" and mine[0]["pack_codes"] == [codes[5]], inbox
        assert mine[0]["staff_name"] == "Ada" and inbox["count"] >= 1 and inbox["total_kobo"] >= 150000

        # a pack that is part of an order cannot be spoiled directly
        r = await c.post(f"/owner/packs/{codes[5]}/spoil", json={"owner_pin": "9999", "reason": "dropped"}, headers=H_ADA)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "PACK_IN_ORDER", r.text

        # manual transfer confirmation: owner session + owner PIN, staff cannot
        url = f"/owner/orders/{pending_id}/confirm-payment"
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

        # ------------------------------------------------------------------ MVP additions
        # customer capture: a name alone is kept on the order; name + phone builds the customer record
        r = (await sync(H_BOLA, order("evt-cust-0001", [codes[11]], "CASH", customer_name="Mama Ngozi")))[0]
        assert r["status"] == "COMPLETED", r
        async with SessionLocal() as db:
            o = (await db.execute(select(m.Order).where(m.Order.client_event_id == "evt-cust-0001"))).scalar_one()
            assert o.customer_name == "Mama Ngozi" and o.customer_id is None and o.order_source == "WALK_IN"
        await sync(H_BOLA, order("evt-cust-0002", [codes[12]], "CASH", customer_name="Tunde A", customer_phone="08031234567"))
        await sync(H_BOLA, order("evt-cust-0003", [codes[13]], "CASH", customer_name="Someone Else", customer_phone="+2348031234567"))
        async with SessionLocal() as db:
            cu = (await db.execute(select(m.Customer).where(m.Customer.phone_e164 == "+2348031234567"))).scalar_one()
            assert cu.name == "Tunde A" and cu.total_orders == 2, (cu.name, cu.total_orders)

        # delivery-app orders: PLATFORM payment, app order number required, completes at once
        r = (await sync(H_BOLA, order("evt-app-0001", [codes[14]], "PLATFORM", order_source="CHOWDECK", external_order_ref="CHD-48291", customer_name="Chowdeck customer")))[0]
        assert r["status"] == "COMPLETED", r
        for event, method, extra, expected in (
            ("evt-app-0002", "PLATFORM", {"order_source": "CHOWDECK"}, "INVALID_PAYLOAD"),  # no app order number
            ("evt-app-0003", "CASH", {"order_source": "GLOVO"}, "SOURCE_PAYMENT_MISMATCH"),  # an app order cannot be paid in cash
            ("evt-app-0004", "PLATFORM", {"order_source": "WALK_IN", "external_order_ref": "x1"}, "SOURCE_PAYMENT_MISMATCH"),
            ("evt-app-0005", "CASH", {"order_source": "NOPE_APP"}, "UNKNOWN_SOURCE"),
            ("evt-app-0006", "CASH", {"order_source": "OWN_DELIVERY"}, "UNKNOWN_SOURCE"),  # retired option
        ):
            r = (await sync(H_BOLA, order(event, [codes[15]], method, **extra)))[0]
            assert r["outcome"] == "REJECTED" and r["error_code"] == expected, (event, r)

        # card: terminal approval code required, then it waits for the owner
        r = (await sync(H_BOLA, order("evt-card-0001", [codes[15]], "POS_CARD")))[0]
        assert r["error_code"] == "INVALID_PAYLOAD", r
        r = (await sync(H_BOLA, order("evt-card-0002", [codes[15]], "POS_CARD", payment_reference="483920", customer_name="Kemi")))[0]
        assert r["status"] == "PENDING_PAYMENT", r
        card_id = r["order_id"]
        inbox = (await c.get("/owner/pending-payments", headers=H_OWNER)).json()
        row = next(p for p in inbox["payments"] if p["order_id"] == card_id)
        assert row["payment_method"] == "POS_CARD" and row["payment_reference"] == "483920" and row["customer_name"] == "Kemi"
        assert (await c.post(f"/owner/orders/{card_id}/confirm-payment", json={"owner_pin": "9999"}, headers=H_BOLA)).status_code == 403
        r = await c.post(f"/owner/orders/{card_id}/confirm-payment", json={"owner_pin": "9999", "note": "POS alert seen"}, headers=H_OWNER)
        assert r.status_code == 200 and r.json()["status"] == "COMPLETED", r.text

        # transfers: sender name always required; the session id is optional
        r = (await sync(H_BOLA, order("evt-tr-0001", [codes[16]], "BANK_TRANSFER")))[0]
        assert r["error_code"] == "INVALID_PAYLOAD", r
        r = (await sync(H_BOLA, order("evt-tr-0004", [codes[17]], "BANK_TRANSFER", is_offline=True, offline_sender_name="No Session")))[0]
        assert r["status"] == "PENDING_SYNC_VERIFICATION", r
        r2 = await c.post(f"/owner/orders/{r['order_id']}/confirm-payment", json={"owner_pin": "9999"}, headers=H_OWNER)
        assert r2.status_code == 200, r2.text

        # void with "return to shelf": the sealed pack goes back on sale, the order line is released
        r = (await sync(H_BOLA, order("evt-tr-0002", [codes[16]], "BANK_TRANSFER", offline_sender_name="Bisi Ade")))[0]
        assert r["status"] == "PENDING_PAYMENT", r
        shelf_order = r["order_id"]
        vr = await c.post(f"/owner/orders/{shelf_order}/void", json={"owner_pin": "9999", "reason": "customer changed mind", "return_to_shelf": True}, headers=H_BOLA)
        assert vr.status_code == 200, vr.text
        async with SessionLocal() as db:
            pk = (await db.execute(select(m.QRPack).where(m.QRPack.code == codes[16]))).scalar_one()
            assert pk.status is m.QRPackStatus.PRINTED and pk.order_id is None and pk.reserved_by_staff_id is None
            released = (await db.execute(select(func.count()).select_from(m.OrderItem).where(m.OrderItem.order_id == uuid.UUID(shelf_order), m.OrderItem.released_at.is_not(None)))).scalar_one()
            assert released == 1
            assert (await db.execute(select(m.AuditLog).where(m.AuditLog.action == m.AuditAction.VOID).order_by(m.AuditLog.created_at.desc()).limit(1))).scalar_one().details["returned_to_shelf"] is True
        r = (await sync(H_BOLA, order("evt-tr-0003", [codes[16]], "CASH")))[0]
        assert r["status"] == "COMPLETED", r  # the same pack sold again
        print("ok  customer name/phone, delivery-app orders, card + transfer owner confirmation, return-to-shelf")

        # owner screens: summary split by method and source, recent feed with filters
        summ = (await c.get("/owner/summary", headers=H_OWNER)).json()
        assert summ["by_source"].get("CHOWDECK") == 150000 and summ["by_method"].get("PLATFORM") == 150000, summ
        assert summ["completed_orders"] >= 8 and summ["voided_orders"] >= 2 and summ["pending_orders"] >= 0, summ
        assert (await c.get("/owner/summary", headers=H_ADA)).status_code == 403
        recent = (await c.get("/owner/orders/recent?limit=5&source=CHOWDECK", headers=H_OWNER)).json()
        assert len(recent) == 1 and recent[0]["external_order_ref"] == "CHD-48291" and recent[0]["staff_name"] == "Bola", recent
        print("ok  owner summary by method/source and recent-orders feed")

        # live feed: the owner's event stream sees new orders; staff cannot open it
        assert (await c.get("/owner/events?max_events=1", headers=H_ADA)).status_code == 403
        stream = asyncio.create_task(c.get("/owner/events?max_events=2", headers=H_OWNER))
        await asyncio.sleep(0.5)
        await sync(H_BOLA, order("evt-live-0001", [codes[18]], "CASH"))
        await sync(H_BOLA, order("evt-live-0002", [codes[19]], "CASH"))
        resp = await asyncio.wait_for(stream, 10)
        assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/event-stream")
        assert resp.text.count("event: order_created") == 2, resp.text
        print("ok  live event stream delivers order_created events to the owner only")

        # Telegram alerts: waiting payments, voids; never plain cash sales
        from app.services import notifier

        sent: list[str] = []

        async def fake_post(text: str) -> None:
            sent.append(text)

        notifier._post_telegram = fake_post  # type: ignore[assignment]
        os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"; os.environ["TELEGRAM_OWNER_CHAT_ID"] = "42"; get_settings.cache_clear()
        r = (await sync(H_BOLA, order("evt-tg-0001", [codes[20]], "POS_CARD", payment_reference="777111", customer_name="Alert Test")))[0]
        await sync(H_BOLA, order("evt-tg-0002", [codes[21]], "CASH"))
        await asyncio.sleep(0.2)
        assert len(sent) == 1 and "needs your confirmation" in sent[0] and "₦1,500" in sent[0] and "Bola" in sent[0] and "777111" in sent[0], sent
        await c.post(f"/owner/orders/{r['order_id']}/void", json={"owner_pin": "9999", "reason": "walked out"}, headers=H_BOLA)
        await asyncio.sleep(0.2)
        assert len(sent) == 2 and "voided" in sent[1] and "walked out" in sent[1], sent
        # a cashier adds a new delivery app: allowed, the owner is told, the owner can switch it off
        r = await c.post("/pos/order-sources", json={"name": "Food  Co"}, headers=H_BOLA)
        assert r.status_code == 201 and r.json()["code"] == "FOOD_CO" and r.json()["is_platform"], r.text
        await asyncio.sleep(0.2)
        assert any("New delivery app added: Food Co" in t and "Bola" in t for t in sent), sent
        assert (await c.post("/pos/order-sources", json={"name": "food co"}, headers=H_ADA)).status_code == 409
        names = {s["code"] for s in (await c.get("/pos/order-sources", headers=H_ADA)).json()}
        assert {"WALK_IN", "PHONE_ORDER", "CHOWDECK", "GLOVO", "FOOD_CO"} <= names and "OWN_DELIVERY" not in names and "OTHER_APP" not in names, names
        r = (await sync(H_BOLA, order("evt-app-0007", [codes[22]], "PLATFORM", order_source="FOOD_CO", external_order_ref="FC-1")))[0]
        assert r["status"] == "COMPLETED", r
        assert (await c.post("/owner/order-sources/FOOD_CO/active", json={"active": False}, headers=H_BOLA)).status_code == 403
        assert (await c.post("/owner/order-sources/WALK_IN/active", json={"active": False}, headers=H_OWNER)).status_code == 409
        assert (await c.post("/owner/order-sources/FOOD_CO/active", json={"active": False}, headers=H_OWNER)).status_code == 200
        r = (await sync(H_BOLA, order("evt-app-0008", [codes[23]], "PLATFORM", order_source="FOOD_CO", external_order_ref="FC-2")))[0]
        assert r["error_code"] == "UNKNOWN_SOURCE", r
        assert (await c.post("/pos/order-sources", json={"name": "Food Co"}, headers=H_BOLA)).json()["detail"]["code"] == "SOURCE_DISABLED"
        assert (await c.post("/owner/order-sources/FOOD_CO/active", json={"active": True}, headers=H_OWNER)).status_code == 200
        os.environ.pop("TELEGRAM_BOT_TOKEN"); os.environ.pop("TELEGRAM_OWNER_CHAT_ID"); get_settings.cache_clear()
        # owner username/PIN change: the app only makes the code; it needs the owner session, the owner PIN and a configured bot
        body_reset = {"change": "PIN", "owner_pin": "9999"}
        assert (await c.post("/owner/credential-reset", json=body_reset, headers=H_BOLA)).status_code == 403
        r = await c.post("/owner/credential-reset", json=body_reset, headers=H_OWNER)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "TELEGRAM_NOT_SET_UP", r.text
        os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"; os.environ["TELEGRAM_OWNER_CHAT_ID"] = "42"; get_settings.cache_clear()
        r = await c.post("/owner/credential-reset", json=body_reset, headers=H_OWNER)
        assert r.status_code == 200 and len(r.json()["code"]) == 6 and r.json()["expires_in_seconds"] == 600, r.text
        os.environ.pop("TELEGRAM_BOT_TOKEN"); os.environ.pop("TELEGRAM_OWNER_CHAT_ID"); get_settings.cache_clear()
        print("ok  credential reset code: owner session + PIN + bot configured")
        print("ok  Telegram alerts for waiting payments and voids; delivery apps added by staff, switched off by the owner")

        # cookie sessions: HttpOnly cookie for the PWA, CSRF header required, logout clears it
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as cc:
            r = await cc.post("/auth/login", json={"username": "owner", "pin": "9999"})
            sc = r.headers["set-cookie"].lower()
            assert "httponly" in sc and "samesite=strict" in sc and "path=/api/v1" in sc and "fab_session=" in sc, sc
            assert (await cc.get("/auth/me")).status_code == 200  # cookie alone authenticates reads
            body = {"owner_pin": "9999", "reason": "csrf probe"}
            assert (await cc.post("/owner/packs/NOPE-00000000-0000/spoil", json=body)).status_code == 403  # no CSRF header
            bad = {"X-Requested-With": "fab-pwa", "Origin": "http://evil.example"}
            assert (await cc.post("/owner/packs/NOPE-00000000-0000/spoil", json=body, headers=bad)).status_code == 403
            ok = {"X-Requested-With": "fab-pwa", "Origin": "http://localhost:5173"}
            assert (await cc.post("/owner/packs/NOPE-00000000-0000/spoil", json=body, headers=ok)).status_code == 404  # passed auth
            assert (await cc.post("/auth/logout")).status_code == 403
            assert (await cc.post("/auth/logout", headers=ok)).status_code == 204
            assert (await cc.get("/auth/me")).status_code == 401
        os.environ["ENVIRONMENT"] = "production"; get_settings.cache_clear()
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as cc:
            r = await cc.post("/auth/login", json={"username": "owner", "pin": "9999"})
            assert r.json()["token"] is None and "secure" in r.headers["set-cookie"].lower(), r.text
        os.environ.pop("ENVIRONMENT"); get_settings.cache_clear()
        print("ok  HttpOnly/SameSite cookie sessions, CSRF checks, production hides the token from the body")

        # ------------------------------------------------------------------ offline catalogue
        cat = (await c.get("/pos/packs/catalog", headers=H_ADA)).json()
        async with SessionLocal() as db:
            printed = set((await db.execute(select(m.QRPack.code).where(m.QRPack.status == m.QRPackStatus.PRINTED))).scalars())
        got = {p["code"] for p in cat["packs"]}
        assert got == printed and not cat["truncated"] and codes[1] not in got and codes[8] not in got, (got, printed)
        assert all(p["menu_item_name"] == "Jollof Rice & Chicken" and p["price_kobo"] == 150000 for p in cat["packs"])
        print("ok  offline catalogue lists exactly the PRINTED packs")

        # ------------------------------------------------------------------ owner admin: shift view, menu, staff
        cur = (await c.get("/shifts/current", headers=H_ADA)).json()
        assert cur["opening_cash_kobo"] == 500000 and set(cur) == {"shift_id", "opened_at", "opening_cash_kobo"}, cur  # still blind
        assert (await c.get("/shifts/current", headers=H_CARL)).status_code == 404

        r = await c.post("/owner/menu-items", json={"code": "ric", "name": "Fried Rice", "price_kobo": 200000}, headers=H_OWNER)
        assert r.status_code == 201 and r.json()["code"] == "RIC", r.text
        ric_id = r.json()["id"]
        assert (await c.post("/owner/menu-items", json={"code": "RIC", "name": "Dup", "price_kobo": 1}, headers=H_OWNER)).status_code == 409
        assert (await c.post("/owner/menu-items", json={"code": "XYZ", "name": "Nope", "price_kobo": 1}, headers=H_ADA)).status_code == 403
        assert (await c.post(f"/owner/menu-items/{ric_id}", json={"price_kobo": 220000}, headers=H_OWNER)).json()["price_kobo"] == 220000
        assert {i["code"] for i in (await c.get("/pos/menu-items", headers=H_ADA)).json()} == {"JOL", "RIC"}
        rb = await c.post("/pos/qr-batches", json={"menu_item_id": ric_id, "quantity": 2}, headers=H_OWNER)
        assert rb.status_code == 201
        async with SessionLocal() as db:
            ric_prices = set((await db.execute(select(m.QRPack.price_kobo).where(m.QRPack.code.like("RIC-%")))).scalars())
        assert ric_prices == {220000}, ric_prices  # new price applies to packs printed after the change

        assert (await c.post("/owner/staff", json={"username": "eve", "full_name": "Eve", "pin": "5827", "owner_pin": "9999"}, headers=H_ADA)).status_code == 403
        assert (await c.post("/owner/staff", json={"username": "eve", "full_name": "Eve", "pin": "5827", "owner_pin": "0000"}, headers=H_OWNER)).status_code == 403
        assert (await c.post("/owner/staff", json={"username": "eve", "full_name": "Eve", "pin": "1234", "owner_pin": "9999"}, headers=H_OWNER)).json()["detail"]["code"] == "WEAK_PIN"
        assert (await c.post("/owner/staff", json={"username": "eve", "full_name": "Eve", "pin": "5827", "owner_pin": "9999"}, headers=H_OWNER)).status_code == 201
        assert (await c.post("/owner/staff", json={"username": "eve", "full_name": "Eve 2", "pin": "5827", "owner_pin": "9999"}, headers=H_OWNER)).status_code == 409
        H_EVE = await login("eve", "5827")
        eve_id = next(s["id"] for s in (await c.get("/owner/staff", headers=H_OWNER)).json() if s["username"] == "eve")
        r = await c.post(f"/owner/staff/{eve_id}/reset-pin", json={"new_pin": "7391", "owner_pin": "9999"}, headers=H_OWNER)
        assert r.status_code == 200, r.text
        assert (await c.get("/auth/me", headers=H_EVE)).status_code == 401  # old session ended
        H_EVE = await login("eve", "7391")
        assert (await c.post(f"/owner/staff/{eve_id}/active", json={"active": False, "owner_pin": "9999"}, headers=H_OWNER)).status_code == 200
        assert (await c.get("/auth/me", headers=H_EVE)).status_code == 401
        assert (await c.post("/auth/login", json={"username": "eve", "pin": "7391"})).status_code == 401  # deactivated
        assert (await c.post(f"/owner/staff/{owner_id}/active", json={"active": False, "owner_pin": "9999"}, headers=H_OWNER)).status_code == 404  # owners are not managed here
        assert await count(m.AuditLog, m.AuditLog.action.in_([m.AuditAction.STAFF_CREATED, m.AuditAction.STAFF_UPDATED])) == 3
        print("ok  shift view stays blind; menu items and new prices; staff create / reset PIN / deactivate with owner PIN")

        # ------------------------------------------------------------------ hardening
        pre = await c.options("/pos/scan-pack", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
        assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "http://localhost:5173", pre.headers
        evil = await c.options("/pos/scan-pack", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
        assert "access-control-allow-origin" not in evil.headers
        h = (await c.get("http://t/healthz")).headers
        assert h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store" and h["x-frame-options"] == "DENY"
        assert (await c.post("/auth/login", content=b"x" * 1_100_000, headers={"Content-Type": "application/json"})).status_code == 413
        print("ok  CORS allow-list, security headers, body-size cap")

        # ------------------------------------------------------------------ the web app is served by the API
        root = await c.get("http://t/")
        assert root.status_code == 200 and "FAB-APP" in root.text and root.headers["cache-control"] == "no-cache"
        assert "FAB-APP" in (await c.get("http://t/inbox")).text  # client-side route -> index.html
        sw = await c.get("http://t/sw.js")
        assert "service worker" in sw.text and sw.headers["cache-control"] == "no-cache"
        asset = await c.get("http://t/assets/app-abc123.js")
        assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
        miss = await c.get("/auth/nope")
        assert miss.status_code == 404 and "FAB-APP" not in miss.text  # a wrong API URL is not the web page
        for sneaky in ("http://t/..%2fsecret.txt", "http://t/%2e%2e/secret.txt", "http://t/assets/..%2f..%2fsecret.txt"):
            r = await c.get(sneaky)
            assert "TOP-SECRET" not in r.text, sneaky
        assert (await c.get("http://t/healthz")).json() == {"status": "ok"}
        print("ok  the API serves the built web app (SPA routes, cache rules, no path escape, API 404s stay API)")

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
        assert (await c.get("/shifts/current", headers=H_ADA2)).status_code == 404
        print("ok  blind close: variances after blind input, sessions revoked:", out)
    print("\nALL SMOKE CHECKS PASSED")
    await rec.close_moniepoint_client()
    await engine.dispose()


asyncio.run(main())
