"""Order lifecycle helpers shared by the POS router, webhook and reconciler."""

import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AuditAction,
    AuditSeverity,
    Customer,
    Order,
    OrderStatus,
    QRPack,
    QRPackStatus,
    ShiftSession,
)
from app.services.audit import write_audit

# Orders a provider credit may settle.
CLAIMABLE_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.PENDING_PAYMENT,
        OrderStatus.PENDING_SYNC_VERIFICATION,
        OrderStatus.UNVERIFIED_DISCREPANCY,
    }
)


async def upsert_customer(db: AsyncSession, phone_e164: str, name: str | None = None) -> uuid.UUID:
    """Insert-or-touch a Customer by normalised phone; returns its id. A known name is never overwritten."""
    insert = pg_insert(Customer).values(
        id=uuid.uuid4(), phone_e164=phone_e164, name=name, total_orders=0, total_spent_kobo=0
    )
    stmt = insert.on_conflict_do_update(
        index_elements=["phone_e164"],
        set_={"updated_at": func.now(), "name": func.coalesce(Customer.name, insert.excluded.name)},
    ).returning(Customer.id)
    return (await db.execute(stmt)).scalar_one()


async def adjust_shift_unverified_total(db: AsyncSession, shift_id: uuid.UUID, delta_kobo: int) -> None:
    """Atomically add `delta_kobo` (may be negative) to a shift's unverified-transfer counter."""
    await db.execute(
        update(ShiftSession)
        .where(ShiftSession.id == shift_id)
        .values(
            unverified_offline_transfer_total_kobo=func.greatest(
                ShiftSession.unverified_offline_transfer_total_kobo + delta_kobo, 0
            )
        )
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(ShiftSession)
        .where(ShiftSession.id == shift_id)
        .values(has_unverified_transfers=ShiftSession.unverified_offline_transfer_total_kobo > 0)
        .execution_options(synchronize_session=False)
    )


async def complete_order(db: AsyncSession, order: Order, *, now: datetime) -> None:
    """Promote an (already row-locked) order to COMPLETED and mark its packs SOLD.

    Caller owns the transaction and must have locked `order` FOR UPDATE.
    """
    previous = order.status
    packs = (
        (
            await db.execute(
                select(QRPack).where(QRPack.order_id == order.id).order_by(QRPack.code).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for pack in packs:
        if pack.status is QRPackStatus.RESERVED:
            pack.status = QRPackStatus.SOLD
            pack.sold_at = now
        elif pack.status is not QRPackStatus.SOLD:
            await write_audit(
                db,
                action=AuditAction.PACK_STATE_ANOMALY,
                severity=AuditSeverity.HIGH,
                entity_type="QRPack",
                entity_id=pack.id,
                details={"code": pack.code, "status": pack.status.value, "order_id": str(order.id)},
            )

    order.status = OrderStatus.COMPLETED
    order.completed_at = now

    if order.customer_id is not None:
        await db.execute(
            update(Customer)
            .where(Customer.id == order.customer_id)
            .values(
                total_orders=Customer.total_orders + 1,
                total_spent_kobo=Customer.total_spent_kobo + order.total_amount_kobo,
                last_order_at=func.greatest(
                    func.coalesce(Customer.last_order_at, order.created_at), order.created_at
                ),
            )
            .execution_options(synchronize_session=False)
        )

    if previous is OrderStatus.UNVERIFIED_DISCREPANCY:
        if order.shift_session_id is not None:
            await adjust_shift_unverified_total(db, order.shift_session_id, -order.total_amount_kobo)
        await write_audit(
            db,
            action=AuditAction.DISCREPANCY_RESOLVED,
            severity=AuditSeverity.INFO,
            entity_type="Order",
            entity_id=order.id,
            details={"amount_kobo": order.total_amount_kobo, "flagged_by_staff_id": str(order.flagged_by_staff_id)},
        )
    await db.flush()
