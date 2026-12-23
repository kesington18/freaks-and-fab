"""Owner-approval endpoints: pending transfers, manual transfer confirmation, void, spoil.

Every state change here needs a valid owner PIN (re-typed each time, never stored by the PWA) and
writes an immutable AuditLog row carrying `approved_by_owner_id`.
"""

import uuid
from collections import defaultdict

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app.deps import CurrentUser, DbSession, OwnerUser
from app.models import (
    AuditAction,
    AuditSeverity,
    Order,
    OrderStatus,
    PaymentMethod,
    PaymentTransaction,
    QRPack,
    QRPackStatus,
    User,
    VerificationSource,
    lock_pack_by_code,
    lock_row,
    utcnow,
)

from app.schemas import (
    ConfirmTransferIn,
    OverrideResult,
    PendingTransferOut,
    PendingTransfersOut,
    SpoilPackIn,
    VoidOrderIn,
)
from app.services.audit import write_audit
from app.services.orders import adjust_shift_unverified_total, complete_order
from app.services.overrides import verify_owner_override

router = APIRouter(prefix="/owner", tags=["owner"])

UNPAID_STATUSES = (
    OrderStatus.PENDING_PAYMENT,
    OrderStatus.PENDING_SYNC_VERIFICATION,
    OrderStatus.UNVERIFIED_DISCREPANCY,
)


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(code, detail={"code": key, "message": message})


@router.get("/pending-transfers", response_model=PendingTransfersOut)
async def pending_transfers(db: DbSession, owner: OwnerUser) -> PendingTransfersOut:
    """Bank-transfer orders still waiting for payment proof, oldest first (the owner's inbox)."""
    now = utcnow()
    rows = (
        await db.execute(
            select(Order, User.full_name)
            .join(User, User.id == Order.staff_id)
            .where(Order.payment_method == PaymentMethod.BANK_TRANSFER, Order.status.in_(UNPAID_STATUSES))
            .order_by(Order.created_at.asc())
        )
    ).all()
    codes: dict[uuid.UUID, list[str]] = defaultdict(list)
    ids = [order.id for order, _ in rows]
    if ids:
        for order_id, code in (
            await db.execute(select(QRPack.order_id, QRPack.code).where(QRPack.order_id.in_(ids)).order_by(QRPack.code))
        ).all():
            codes[order_id].append(code)
    transfers = [
        PendingTransferOut(
            order_id=o.id,
            status=o.status,
            total_amount_kobo=o.total_amount_kobo,
            staff_id=o.staff_id,
            staff_name=staff_name,
            is_offline=o.is_offline,
            offline_sender_name=o.offline_sender_name,
            offline_transfer_session_id=o.offline_transfer_session_id,
            created_at=o.created_at,
            age_minutes=max(0, int((now - o.created_at).total_seconds() // 60)),
            pack_codes=codes[o.id],
        )
        for o, staff_name in rows
    ]
    return PendingTransfersOut(
        generated_at=now,
        count=len(transfers),
        total_kobo=sum(t.total_amount_kobo for t in transfers),
        transfers=transfers,
    )


@router.post("/orders/{order_id}/confirm-transfer", response_model=OverrideResult)
async def confirm_transfer(order_id: uuid.UUID, body: ConfirmTransferIn, db: DbSession, owner: OwnerUser) -> OverrideResult:
    """The owner saw the money in their own bank app and settles the order by hand."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    now = utcnow()
    order = await lock_row(db, Order, order_id)
    if order is None:
        raise _err(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Unknown order")
    if order.payment_method is not PaymentMethod.BANK_TRANSFER or order.status not in UNPAID_STATUSES:
        raise _err(status.HTTP_409_CONFLICT, "NOT_CONFIRMABLE", "Only unpaid bank-transfer orders can be confirmed")

    previous = order.status
    db.add(
        PaymentTransaction(
            id=uuid.uuid4(),
            order_id=order.id,
            provider_transaction_reference=f"MANUAL-{order.id}",
            amount_kobo=order.total_amount_kobo,
            sender_account_name=order.offline_sender_name,
            bank_session_id=order.offline_transfer_session_id,
            raw_payload={"note": body.note, "confirmed_by_owner_id": str(approver.id)},
            verification_source=VerificationSource.MANUAL_OWNER,
            paid_at=now,
        )
    )
    await db.flush()
    await complete_order(db, order, now=now)
    await write_audit(
        db,
        action=AuditAction.TRANSFER_MANUALLY_CONFIRMED,
        severity=AuditSeverity.WARNING,
        actor_user_id=owner.id,
        approved_by_owner_id=approver.id,
        entity_type="Order",
        entity_id=order.id,
        details={
            "amount_kobo": order.total_amount_kobo,
            "previous_status": previous.value,
            "offline_sender_name": order.offline_sender_name,
            "offline_transfer_session_id": order.offline_transfer_session_id,
            "cashier_id": str(order.staff_id),
            "note": body.note,
        },
    )
    await db.commit()
    return OverrideResult(order_id=order.id, status=order.status.value, approved_by_owner_id=approver.id)


@router.post("/orders/{order_id}/void", response_model=OverrideResult)
async def void_order(order_id: uuid.UUID, body: VoidOrderIn, db: DbSession, user: CurrentUser) -> OverrideResult:
    """Void an UNPAID order. Its packs become SPOILED (food may already have left the shop)."""
    approver = await verify_owner_override(db, user, body.owner_pin)
    now = utcnow()
    order = await lock_row(db, Order, order_id)
    if order is None:
        raise _err(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Unknown order")
    if order.status not in UNPAID_STATUSES:
        raise _err(
            status.HTTP_409_CONFLICT,
            "NOT_VOIDABLE",
            "Only unpaid orders can be voided; completed orders need the refund flow",
        )

    previous = order.status
    packs = (
        (await db.execute(select(QRPack).where(QRPack.order_id == order.id).order_by(QRPack.code).with_for_update()))
        .scalars()
        .all()
    )
    for pack in packs:
        if pack.status is QRPackStatus.RESERVED:
            pack.status = QRPackStatus.SPOILED
            pack.spoiled_at = now
    if previous is OrderStatus.UNVERIFIED_DISCREPANCY and order.shift_session_id is not None:
        await adjust_shift_unverified_total(db, order.shift_session_id, -order.total_amount_kobo)
    order.status = OrderStatus.VOIDED
    await write_audit(
        db,
        action=AuditAction.VOID,
        severity=AuditSeverity.HIGH,
        actor_user_id=user.id,
        approved_by_owner_id=approver.id,
        entity_type="Order",
        entity_id=order.id,
        details={
            "reason": body.reason,
            "amount_kobo": order.total_amount_kobo,
            "previous_status": previous.value,
            "pack_codes": [p.code for p in packs],
            "cashier_id": str(order.staff_id),
        },
    )
    await db.commit()
    return OverrideResult(order_id=order.id, status=order.status.value, approved_by_owner_id=approver.id)


@router.post("/packs/{code}/spoil", response_model=OverrideResult)
async def spoil_pack(code: str, body: SpoilPackIn, db: DbSession, user: CurrentUser) -> OverrideResult:
    """Mark a pack that is not part of any order (PRINTED, or abandoned RESERVED) as SPOILED."""
    approver = await verify_owner_override(db, user, body.owner_pin)
    now = utcnow()
    pack = await lock_pack_by_code(db, code.strip().upper())
    if pack is None:
        raise _err(status.HTTP_404_NOT_FOUND, "PACK_NOT_FOUND", "Unknown pack code")
    if pack.status in (QRPackStatus.SOLD, QRPackStatus.SPOILED):
        raise _err(status.HTTP_409_CONFLICT, "PACK_NOT_SPOILABLE", f"Pack is already {pack.status.value}")
    if pack.order_id is not None:
        raise _err(status.HTTP_409_CONFLICT, "PACK_IN_ORDER", "Pack belongs to an order; void the order instead")

    previous = pack.status
    pack.status = QRPackStatus.SPOILED
    pack.spoiled_at = now
    await write_audit(
        db,
        action=AuditAction.PACK_SPOILED,
        severity=AuditSeverity.WARNING,
        actor_user_id=user.id,
        approved_by_owner_id=approver.id,
        entity_type="QRPack",
        entity_id=pack.id,
        details={
            "code": pack.code,
            "reason": body.reason,
            "previous_status": previous.value,
            "reserved_by_staff_id": str(pack.reserved_by_staff_id) if pack.reserved_by_staff_id else None,
        },
    )
    await db.commit()
    return OverrideResult(pack_code=pack.code, status=pack.status.value, approved_by_owner_id=approver.id)
