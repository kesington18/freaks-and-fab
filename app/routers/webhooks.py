"""Moniepoint / Monnify webhook receiver."""

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.deps import DbSession
from app.models import AuditAction, AuditSeverity
from app.security import verify_hmac_sha512
from app.services.audit import write_audit
from app.services.moniepoint_reconciler import (
    SETTLED_STATUSES,
    parse_provider_transaction,
    process_webhook_transaction,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

SIGNATURE_HEADERS = ("monnify-signature", "moniepoint-signature")
HANDLED_EVENTS = frozenset({"SUCCESSFUL_TRANSACTION"})


def _ack(state: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"status": state, **extra}, status_code=status.HTTP_200_OK)


@router.post("/moniepoint")
async def moniepoint_webhook(request: Request, db: DbSession) -> JSONResponse:
    settings = get_settings()
    secret = settings.moniepoint_secret_key.get_secret_value()
    if not secret:
        # Fail closed: never accept unsigned money events because of a missing secret.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhook secret not configured")

    raw_body = await request.body()  # signature is over the exact bytes received
    signature = next((request.headers[h] for h in SIGNATURE_HEADERS if h in request.headers), "")
    if not verify_hmac_sha512(raw_body, signature, secret):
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

    expected_account = settings.moniepoint_virtual_account_number
    if expected_account and txn.destination_account and txn.destination_account != expected_account:
        await write_audit(
            db,
            action=AuditAction.WEBHOOK_UNMATCHED,
            severity=AuditSeverity.WARNING,
            entity_type="PaymentReference",
            entity_id=txn.reference,
            details={"reason": "different destination account", "destination": txn.destination_account},
        )
        await db.commit()
        return _ack("ignored", reason="destination_account")

    outcome = await process_webhook_transaction(db, txn)
    return _ack(outcome.status.value.lower(), order_id=str(outcome.order_id) if outcome.order_id else None)
