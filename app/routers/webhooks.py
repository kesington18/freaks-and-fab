"""Moniepoint / Monnify webhook receiver."""

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.config import Settings, get_settings
from app.deps import DbSession
from app.models import AuditAction, AuditSeverity
from app.security import verify_hmac_sha512
from app.services.audit import write_audit
from app.services.moniepoint_reconciler import (
    SETTLED_STATUSES,
    ReconcilerUnavailable,
    belongs_to_shop_account,
    get_moniepoint_client,
    parse_provider_transaction,
    process_webhook_transaction,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

SIGNATURE_HEADERS = ("monnify-signature", "moniepoint-signature")
HANDLED_EVENTS = frozenset({"SUCCESSFUL_TRANSACTION"})


def _ack(state: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"status": state, **extra}, status_code=status.HTTP_200_OK)


def _source_ip(request: Request, settings: Settings) -> str | None:
    if settings.webhook_trust_forwarded_for:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip()  # last hop = appended by our own proxy
    return request.client.host if request.client else None


def _check_source_ip(request: Request, settings: Settings) -> None:
    allowed = {ip.strip() for ip in settings.webhook_allowed_ips.split(",") if ip.strip()}
    if allowed and _source_ip(request, settings) not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Source IP not allowed")


@router.post("/moniepoint")
async def moniepoint_webhook(request: Request, db: DbSession) -> JSONResponse:
    settings = get_settings()
    if not settings.payment_gateway_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Payment gateway disabled")
    secret = settings.moniepoint_secret_key.get_secret_value()
    if not secret:
        # Fail closed: never accept unsigned money events because of a missing secret.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhook secret not configured")

    _check_source_ip(request, settings)

    raw_body = await request.body()  # signature is over the exact bytes received
    signature = next((request.headers[h] for h in SIGNATURE_HEADERS if h in request.headers), "")
    if signature:
        if not verify_hmac_sha512(raw_body, signature, secret):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")
    else:
        # Unsigned notifications are tolerated ONLY in the sandbox, and only because every one of them is
        # re-verified with Monnify's API below (a forged body cannot pass that check).
        sandbox = "sandbox" in settings.moniepoint_base_url.lower()
        if not (settings.moniepoint_allow_unsigned_webhooks and sandbox and settings.moniepoint_verify_with_api):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    try:
        payload = json.loads(raw_body)
        event_type = str(payload.get("eventType", ""))
        event_data = payload["eventData"]
    except (ValueError, KeyError, AttributeError, TypeError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Malformed payload") from None

    if event_type not in HANDLED_EVENTS:
        return _ack("ignored", reason="event_type")

    try:
        txn = parse_provider_transaction(event_data)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"Invalid transaction: {exc}") from None

    if txn.status not in SETTLED_STATUSES:
        return _ack("ignored", reason="not_settled")
    if txn.currency != "NGN":
        return _ack("ignored", reason="currency")

    if not belongs_to_shop_account(
        txn,
        account_number=settings.moniepoint_virtual_account_number or None,
        account_reference=settings.moniepoint_account_reference or None,
    ):
        await write_audit(
            db,
            action=AuditAction.WEBHOOK_UNMATCHED,
            severity=AuditSeverity.WARNING,
            entity_type="PaymentReference",
            entity_id=txn.reference,
            details={
                "reason": "not the shop reserved account",
                "destination": txn.destination_account,
                "product_type": txn.product_type,
                "product_reference": txn.product_reference,
            },
        )
        await db.commit()
        return _ack("ignored", reason="destination_account")

    if settings.moniepoint_verify_with_api:
        try:
            verified = await get_moniepoint_client().get_transaction(txn.reference)
        except ReconcilerUnavailable as exc:
            logger.warning("webhook %s: could not verify with Monnify: %s", txn.reference, exc)
            # Non-2xx makes Monnify retry the notification later; nothing has been settled.
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Verification unavailable") from None
        if (
            verified is None
            or verified.reference != txn.reference
            or verified.status not in SETTLED_STATUSES
            or verified.currency != "NGN"
            or verified.amount_kobo != txn.amount_kobo
        ):
            await write_audit(
                db,
                action=AuditAction.WEBHOOK_UNMATCHED,
                severity=AuditSeverity.HIGH,
                entity_type="PaymentReference",
                entity_id=txn.reference,
                details={
                    "reason": "webhook not confirmed by Monnify transaction status",
                    "webhook_amount_kobo": txn.amount_kobo,
                    "verified_status": verified.status if verified else None,
                    "verified_amount_kobo": verified.amount_kobo if verified else None,
                },
            )
            await db.commit()
            return _ack("ignored", reason="verification_failed")

    outcome = await process_webhook_transaction(db, txn)
    return _ack(outcome.status.value.lower(), order_id=str(outcome.order_id) if outcome.order_id else None)
