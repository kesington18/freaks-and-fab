"""End-to-end smoke test against a REAL PostgreSQL + a fake Monnify provider.

    DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/fab_test python -m tests.smoke_integration
"""

import asyncio
import json
import os
from urllib.parse import unquote
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/fab_test")
os.environ["MONIEPOINT_SECRET_KEY"] = "whsec"
os.environ["MONIEPOINT_API_KEY"] = "key"
os.environ["MONIEPOINT_VIRTUAL_ACCOUNT_NUMBER"] = "5500000001"
os.environ["BCRYPT_ROUNDS"] = "4"

import httpx  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from app import models as m  # noqa: E402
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


async def main() -> None:
    rec._client = rec.MoniepointClient(http=httpx.AsyncClient(base_url="http://fake", transport=httpx.MockTransport(fake_provider)))
    async with engine.begin() as conn:
        await conn.run_sync(m.Base.metadata.drop_all)
        await conn.run_sync(m.Base.metadata.create_all)

    owner_id, staff_id, staff2_id, item_id = (uuid.uuid4() for _ in range(4))
    async with SessionLocal() as db:
        db.add_all([
            m.User(id=owner_id, username="owner", full_name="Owner", role=m.UserRole.OWNER, pin_hash=hash_pin("9999")),
            m.User(id=staff_id, username="ada", full_name="Ada", role=m.UserRole.STAFF, pin_hash=hash_pin("1111")),
            m.User(id=staff2_id, username="bola", full_name="Bola", role=m.UserRole.STAFF, pin_hash=hash_pin("2222")),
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

    H_OWNER = {"X-User-Id": str(owner_id), "X-User-Pin": "9999"}
    H_ADA = {"X-User-Id": str(staff_id), "X-User-Pin": "1111"}
    H_BOLA = {"X-User-Id": str(staff2_id), "X-User-Pin": "2222"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as c:
        assert (await c.post("/pos/scan-pack", json={"code": "JOL-20261215-0001"}, headers={**H_ADA, "X-User-Pin": "0000"})).status_code == 401

        r = await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 12}, headers=H_OWNER)
        assert r.status_code == 201 and r.content.startswith(b"%PDF"), r.text
        assert (await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 3}, headers=H_ADA)).status_code == 403
        await c.post("/pos/qr-batches", json={"menu_item_id": str(item_id), "quantity": 2}, headers=H_OWNER)
        async with SessionLocal() as db:
            codes = (await db.execute(select(m.QRPack.code).order_by(m.QRPack.sequence))).scalars().all()
        assert len(codes) == 14 and codes[12].endswith("-0013") and len(set(codes)) == 14, codes
        pdf = (await c.get(f"/pos/qr-batches/{r.headers['X-QR-Batch-Id']}/pdf", headers=H_OWNER))
        assert pdf.status_code == 200
        print("ok  batch generation, serial continuity, PDF, reprint, owner-only")

        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 500000}, headers=H_ADA)).status_code == 201
        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 1}, headers=H_ADA)).status_code == 409
        assert (await c.post("/shifts/open", json={"opening_cash_kobo": 0}, headers=H_BOLA)).status_code == 201

        async with SessionLocal() as db:  # shifts "opened" 2h ago so back-dated offline orders belong to them
            await db.execute(text("UPDATE shift_sessions SET opened_at = now() - interval '2 hours'"))
            await db.commit()

        # concurrent double-scan of the same pack by two cashiers: exactly one wins
        a, b = await asyncio.gather(
            c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_ADA),
            c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_BOLA),
        )
        assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
        assert (await c.post("/pos/scan-pack", json={"code": codes[0]}, headers=H_ADA if a.status_code == 200 else H_BOLA)).status_code == 200  # idempotent
        print("ok  concurrent double-scan -> one 200, one 409")

        now = datetime.now(timezone.utc)

        def order(event: str, pack_codes: list[str], method: str, **extra) -> dict:
            return {"client_event_id": event, "payment_method": method, "total_amount_kobo": 150000 * len(pack_codes),
                    "items": [{"pack_code": p} for p in pack_codes], "created_at": (extra.pop("at", now)).isoformat(), **extra}

        # cash order + duplicate resend + bad phone warning
        body = {"orders": [order("evt-cash-0001", [codes[1]], "CASH", customer_phone="0801 234 5678")]}
        r = (await c.post("/pos/orders/sync", json=body, headers=H_ADA)).json()["results"][0]
        assert r["outcome"] == "CREATED" and r["status"] == "COMPLETED", r
        r = (await c.post("/pos/orders/sync", json=body, headers=H_ADA)).json()["results"][0]
        assert r["outcome"] == "DUPLICATE" and r["status"] == "COMPLETED", r
        assert (await c.post("/pos/scan-pack", json={"code": codes[1]}, headers=H_BOLA)).status_code == 409  # SOLD
        async with SessionLocal() as db:
            cust = (await db.execute(select(m.Customer))).scalar_one()
            assert (cust.phone_e164, cust.total_orders, cust.total_spent_kobo) == ("+2348012345678", 1, 150000)
            assert (await db.execute(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == m.AuditAction.SOLD_PACK_RESCAN))).scalar_one() == 1
        print("ok  cash order, idempotent resend, customer upsert, SOLD rescan audited")

        # offline transfer validation
        bad = {"orders": [order("evt-bad-0001", [codes[2]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Ade")]}
        r = (await c.post("/pos/orders/sync", json=bad, headers=H_ADA)).json()["results"][0]
        assert r["outcome"] == "REJECTED" and r["error_code"] == "INVALID_PAYLOAD", r

        # offline transfer matched by name via the provider poll
        FAKE_CREDITS[:] = [credit("MNFY|1", 1500, now, "BELLO ADE JOHN", "090405261215102345123456789012")]
        ok = order("evt-xfer-0001", [codes[2]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Ade Bello", offline_transfer_session_id="789012")
        r = (await c.post("/pos/orders/sync", json={"orders": [ok]}, headers=H_ADA)).json()["results"][0]
        assert r["outcome"] == "CREATED" and r["status"] == "COMPLETED" and r["reconcile_outcome"] == "RECONCILED", r
        # same credit must not settle a second order of the same amount (1-to-1 claim lock)
        old = now - timedelta(minutes=30)
        FAKE_CREDITS[:] = [credit("MNFY|1", 1500, old, "BELLO ADE JOHN", "090405261215102345123456789012")]
        ok2 = order("evt-xfer-0002", [codes[3]], "BANK_TRANSFER", at=old, is_offline=True, offline_sender_name="Ade Bello", offline_transfer_session_id="789012")
        r = (await c.post("/pos/orders/sync", json={"orders": [ok2]}, headers=H_ADA)).json()["results"][0]
        assert r["status"] == "UNVERIFIED_DISCREPANCY" and r["reconcile_outcome"] == "FLAGGED_DISCREPANCY", r
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 150000 and shift.has_unverified_transfers
            pt = (await db.execute(select(m.PaymentTransaction))).scalars().all()
            assert len(pt) == 1 and pt[0].verification_source is m.VerificationSource.RECONCILED_POLL
            high = (await db.execute(select(func.count()).select_from(m.AuditLog).where(m.AuditLog.action == m.AuditAction.OFFLINE_TRANSFER_UNVERIFIED, m.AuditLog.severity == m.AuditSeverity.HIGH))).scalar_one()
            assert high == 1
        print("ok  offline transfer: matched+completed, second claim blocked, discrepancy flagged (shift counter + HIGH audit)")

        # recent offline order, provider has nothing yet -> stays pending (inside NIP grace)
        FAKE_CREDITS[:] = []
        pend = order("evt-xfer-0003", [codes[4]], "BANK_TRANSFER", is_offline=True, offline_sender_name="Kemi Ade", offline_transfer_session_id="555555")
        r = (await c.post("/pos/orders/sync", json={"orders": [pend]}, headers=H_ADA)).json()["results"][0]
        assert r["status"] == "PENDING_SYNC_VERIFICATION" and r["reconcile_outcome"] == "PENDING", r

        # webhook: bad signature, then valid one completes the pending order
        evt = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|2", 1500, now, "KEMI ADEWALE", "090405261215102355555555555555")}
        raw = json.dumps(evt).encode()
        assert (await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": "00"})).status_code == 401
        sig = compute_hmac_sha512(raw, "whsec")
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": sig})
        assert w.status_code == 200 and w.json()["status"] == "completed", w.text
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": sig})
        assert w.json()["status"] == "duplicate", w.text
        # wrong amount -> unmatched, audited, 200
        evt["eventData"] = credit("MNFY|3", 1499.99, now, "KEMI ADEWALE", "1")
        raw = json.dumps(evt).encode()
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": compute_hmac_sha512(raw, "whsec")})
        assert w.json()["status"] == "unmatched", w.text
        # late webhook resolves the flagged discrepancy and rolls the shift counter back
        evt["eventData"] = credit("MNFY|4", 1500, old, "BELLO ADE", "090405261215102345123456789012")
        raw = json.dumps(evt).encode()
        w = await c.post("/webhooks/moniepoint", content=raw, headers={"monnify-signature": compute_hmac_sha512(raw, "whsec")})
        assert w.json()["status"] == "completed", w.text
        async with SessionLocal() as db:
            shift = (await db.execute(select(m.ShiftSession).where(m.ShiftSession.staff_id == staff_id))).scalar_one()
            assert shift.unverified_offline_transfer_total_kobo == 0 and not shift.has_unverified_transfers
            statuses = (await db.execute(select(m.QRPack.status).where(m.QRPack.code.in_(codes[1:5])))).scalars().all()
            assert all(s is m.QRPackStatus.SOLD for s in statuses), statuses
        print("ok  webhook: HMAC, dup, unmatched, completes pending, late credit resolves discrepancy")

        # hardening: unsigned webhook rejected by default
        from app.config import get_settings  # noqa: E402

        forged = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|9", 1500, now, "KEMI ADEWALE", "090405261215102355555555555555")}
        raw_forged = json.dumps(forged).encode()
        assert (await c.post("/webhooks/moniepoint", content=raw_forged)).status_code == 401
        # sandbox-only unsigned mode: accepted only when Monnify itself confirms the transaction
        os.environ["MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS"] = "true"; get_settings.cache_clear()
        w = await c.post("/webhooks/moniepoint", content=raw_forged)
        assert w.status_code == 200 and w.json()["status"] in {"unmatched", "completed", "duplicate"}, w.text
        fake = {"eventType": "SUCCESSFUL_TRANSACTION", "eventData": credit("MNFY|FAKE", 1500, now, "KEMI ADEWALE", "1")}
        KNOWN.pop("MNFY|FAKE")  # Monnify has never heard of this reference
        w = await c.post("/webhooks/moniepoint", content=json.dumps(fake).encode())
        assert w.json() == {"status": "ignored", "reason": "verification_failed"}, w.text
        os.environ.pop("MONIEPOINT_ALLOW_UNSIGNED_WEBHOOKS"); get_settings.cache_clear()
        # signed but amount differs from Monnify's record -> not trusted
        lying = credit("MNFY|LIE", 1500, now, "KEMI ADEWALE", "1")
        KNOWN["MNFY|LIE"] = {**lying, "amountPaid": 15.0}
        raw_lie = json.dumps({"eventType": "SUCCESSFUL_TRANSACTION", "eventData": lying}).encode()
        w = await c.post("/webhooks/moniepoint", content=raw_lie, headers={"monnify-signature": compute_hmac_sha512(raw_lie, "whsec")})
        assert w.json() == {"status": "ignored", "reason": "verification_failed"}, w.text
        # IP allow-list
        os.environ["WEBHOOK_ALLOWED_IPS"] = "10.9.9.9"; get_settings.cache_clear()
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers={"monnify-signature": compute_hmac_sha512(raw_lie, "whsec")})).status_code == 403
        os.environ["WEBHOOK_ALLOWED_IPS"] = "127.0.0.1"; get_settings.cache_clear()
        assert (await c.post("/webhooks/moniepoint", content=raw_lie, headers={"monnify-signature": compute_hmac_sha512(raw_lie, "whsec")})).status_code == 200
        os.environ.pop("WEBHOOK_ALLOWED_IPS"); get_settings.cache_clear()
        print("ok  webhook hardening: unsigned refused, sandbox-unsigned needs API confirmation, mismatched amount refused, IP allow-list")

        # offline pack conflict: Bola tries to sell a pack Ada already sold
        conflict = {"orders": [order("evt-conf-0001", [codes[1]], "CASH")]}
        r = (await c.post("/pos/orders/sync", json=conflict, headers=H_BOLA)).json()["results"][0]
        assert r["outcome"] == "REJECTED" and r["error_code"] == "PACK_UNAVAILABLE", r
        print("ok  offline sale of an already-sold pack rejected + audited")

        # blind close: Ada has 9 PRINTED packs left in the shop (14 - 5 reserved/sold, minus Bola's reserved one)
        async with SessionLocal() as db:
            printed = (await db.execute(select(func.count()).select_from(m.QRPack).where(m.QRPack.status == m.QRPackStatus.PRINTED))).scalar_one()
        r = await c.post("/shifts/blind-close", json={"physical_cash_kobo": 600000, "physical_pack_count": printed - 1}, headers=H_ADA)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["expected_cash_kobo"] == 500000 + 150000 and out["cash_variance_kobo"] == -50000, out
        assert out["pack_variance"] == -1 and out["has_cash_variance"] and out["has_pack_variance"], out
        assert (await c.post("/shifts/blind-close", json={"physical_cash_kobo": 0, "physical_pack_count": 0}, headers=H_ADA)).status_code == 404
        print("ok  blind close: variances computed after physical inputs recorded:", out)
    print("\nALL SMOKE CHECKS PASSED")
    await rec.close_moniepoint_client()
    await engine.dispose()


asyncio.run(main())
