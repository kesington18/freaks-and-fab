"""Owner endpoints: live feed, inbox of unpaid orders, daily summary, and PIN-approved actions.

Every state change here needs a valid owner PIN (re-typed each time, never stored by the PWA) and
writes an immutable AuditLog row carrying `approved_by_owner_id`.
"""

import asyncio
import json
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, update

from app.config import get_settings
from app.deps import CurrentUser, DbSession, OwnerUser
from app.models import (
    AuditAction,
    AuditSeverity,
    AuthSession,
    Customer,
    MenuItem,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentMethod,
    PaymentTransaction,
    QRPack,
    QRPackStatus,
    User,
    UserRole,
    VerificationSource,
    lock_pack_by_code,
    lock_row,
    utcnow,
)
from app.schemas import (
    ConfirmTransferIn,
    CredentialResetIn,
    CredentialResetOut,
    MenuItemCreateIn,
    MenuItemOut,
    MenuItemUpdateIn,
    OpeningFloatOut,
    OrderSourceActiveIn,
    OrderSourceOut,
    StaffActiveIn,
    StaffCreateIn,
    StaffOut,
    StaffResetPinIn,
    ShopSettingsIn,
    OverrideResult,
    PendingPaymentOut,
    PendingPaymentsOut,
    RecentOrderOut,
    SpoilPackIn,
    SummaryOut,
    SummaryRow,
    VoidOrderIn,
)
from app.services.announce import METHOD_LABEL
from app.services.audit import write_audit
from app.services.events import bus, publish
from app.services.notifier import notify_owner
from app.services.orders import adjust_shift_unverified_total, complete_order
from app.services.overrides import verify_owner_override
from app.services.qr_generator import format_naira
from app.services.settings_store import get_opening_float, set_opening_float
from app.security import hash_pin
from app.services import credential_reset

router = APIRouter(prefix="/owner", tags=["owner"])

UNPAID_STATUSES = (
    OrderStatus.PENDING_PAYMENT,
    OrderStatus.PENDING_SYNC_VERIFICATION,
    OrderStatus.UNVERIFIED_DISCREPANCY,
)
OWNER_CONFIRMABLE = (PaymentMethod.BANK_TRANSFER, PaymentMethod.POS_CARD)


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(code, detail={"code": key, "message": message})


async def _pack_codes(db: DbSession, order_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    codes: dict[uuid.UUID, list[str]] = defaultdict(list)
    if order_ids:
        rows = await db.execute(
            select(OrderItem.order_id, QRPack.code)
            .join(QRPack, QRPack.id == OrderItem.qr_pack_id)
            .where(OrderItem.order_id.in_(order_ids))
            .order_by(QRPack.code)
        )
        for order_id, code in rows.all():
            codes[order_id].append(code)
    return codes


# --------------------------------------------------------------------------- live feed
@router.get("/events")
async def live_events(
    request: Request,
    db: DbSession,
    owner: OwnerUser,
    max_events: int | None = Query(default=None, ge=1, description="Close after N events (tests)"),
) -> StreamingResponse:
    """Server-Sent Events: `order_created`, `order_updated`, `order_voided`, `pack_spoiled`, ...
    Open with `new EventSource(url, { withCredentials: true })` - the session cookie authenticates it."""
    await db.rollback()  # release the pooled DB connection: the stream itself needs none
    queue = bus.subscribe()

    async def stream() -> AsyncIterator[str]:
        sent = 0
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: {event['kind']}\ndata: {json.dumps(event)}\n\n"
                sent += 1
                if max_events is not None and sent >= max_events:
                    break
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/orders/recent", response_model=list[RecentOrderOut])
async def recent_orders(
    db: DbSession,
    owner: OwnerUser,
    limit: int = Query(default=50, ge=1, le=200),
    source: str | None = Query(default=None, pattern=r"^[A-Z0-9_]{2,32}$"),
    order_status: OrderStatus | None = Query(default=None, alias="status"),
) -> list[RecentOrderOut]:
    """Latest orders of every kind (cash, card, transfer, delivery app) for the owner's feed."""
    stmt = (
        select(Order, User.full_name, Customer.phone_e164)
        .join(User, User.id == Order.staff_id)
        .outerjoin(Customer, Customer.id == Order.customer_id)
        .order_by(Order.created_at.desc())
        .limit(limit)
    )
    if source is not None:
        stmt = stmt.where(Order.order_source == source)
    if order_status is not None:
        stmt = stmt.where(Order.status == order_status)
    rows = (await db.execute(stmt)).all()
    codes = await _pack_codes(db, [o.id for o, _, _ in rows])
    return [
        RecentOrderOut(
            order_id=o.id,
            created_at=o.created_at,
            status=o.status,
            payment_method=o.payment_method,
            order_source=o.order_source,
            total_amount_kobo=o.total_amount_kobo,
            staff_name=staff_name,
            customer_name=o.customer_name,
            customer_phone=phone,
            offline_sender_name=o.offline_sender_name,
            payment_reference=o.payment_reference,
            external_order_ref=o.external_order_ref,
            pack_codes=codes[o.id],
        )
        for o, staff_name, phone in rows
    ]


@router.get("/summary", response_model=SummaryOut)
async def daily_summary(db: DbSession, owner: OwnerUser, day: date | None = None) -> SummaryOut:
    """Sales for one shop-local day, split by how they were paid and where the order came from."""
    tz = ZoneInfo(get_settings().shop_timezone)
    target = day or datetime.now(tz).date()
    start = datetime.combine(target, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = start + timedelta(days=1)  # no DST in Lagos; fine for a daily total
    rows = (
        await db.execute(
            select(
                Order.payment_method,
                Order.order_source,
                Order.status,
                func.count(),
                func.coalesce(func.sum(Order.total_amount_kobo), 0),
            )
            .where(Order.created_at >= start, Order.created_at < end)
            .group_by(Order.payment_method, Order.order_source, Order.status)
        )
    ).all()
    by_method: dict[str, int] = defaultdict(int)
    by_source: dict[str, int] = defaultdict(int)
    out = SummaryOut(
        day=target.isoformat(),
        completed_orders=0,
        completed_total_kobo=0,
        pending_orders=0,
        pending_total_kobo=0,
        voided_orders=0,
        by_method={},
        by_source={},
        rows=[],
    )
    for method, source, order_status, orders, total in rows:
        total = int(total)
        out.rows.append(SummaryRow(payment_method=method, order_source=source, status=order_status, orders=orders, total_kobo=total))
        if order_status is OrderStatus.COMPLETED:
            out.completed_orders += orders
            out.completed_total_kobo += total
            by_method[method.value] += total
            by_source[source] += total
        elif order_status is OrderStatus.VOIDED:
            out.voided_orders += orders
        else:
            out.pending_orders += orders
            out.pending_total_kobo += total
    out.by_method, out.by_source = dict(by_method), dict(by_source)
    return out


# --------------------------------------------------------------------------- inbox
@router.get("/pending-payments", response_model=PendingPaymentsOut)
async def pending_payments(db: DbSession, owner: OwnerUser) -> PendingPaymentsOut:
    """Card and bank-transfer orders waiting for the owner to confirm, oldest first (the owner's inbox)."""
    now = utcnow()
    rows = (
        await db.execute(
            select(Order, User.full_name)
            .join(User, User.id == Order.staff_id)
            .where(Order.payment_method.in_(OWNER_CONFIRMABLE), Order.status.in_(UNPAID_STATUSES))
            .order_by(Order.created_at.asc())
        )
    ).all()
    codes = await _pack_codes(db, [o.id for o, _ in rows])
    payments = [
        PendingPaymentOut(
            order_id=o.id,
            status=o.status,
            payment_method=o.payment_method,
            order_source=o.order_source,
            total_amount_kobo=o.total_amount_kobo,
            staff_id=o.staff_id,
            staff_name=staff_name,
            is_offline=o.is_offline,
            customer_name=o.customer_name,
            offline_sender_name=o.offline_sender_name,
            offline_transfer_session_id=o.offline_transfer_session_id,
            payment_reference=o.payment_reference,
            external_order_ref=o.external_order_ref,
            created_at=o.created_at,
            age_minutes=max(0, int((now - o.created_at).total_seconds() // 60)),
            pack_codes=codes[o.id],
        )
        for o, staff_name in rows
    ]
    return PendingPaymentsOut(
        generated_at=now,
        count=len(payments),
        total_kobo=sum(p.total_amount_kobo for p in payments),
        payments=payments,
    )


# --------------------------------------------------------------------------- PIN-approved actions
@router.post("/orders/{order_id}/confirm-payment", response_model=OverrideResult)
async def confirm_payment(order_id: uuid.UUID, body: ConfirmTransferIn, db: DbSession, owner: OwnerUser) -> OverrideResult:
    """The owner saw the transfer in their bank app (or the card alert on the POS) and settles the order."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    now = utcnow()
    order = await lock_row(db, Order, order_id)
    if order is None:
        raise _err(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Unknown order")
    if order.payment_method not in OWNER_CONFIRMABLE or order.status not in UNPAID_STATUSES:
        raise _err(status.HTTP_409_CONFLICT, "NOT_CONFIRMABLE", "Only unpaid card or bank-transfer orders can be confirmed")

    previous = order.status
    db.add(
        PaymentTransaction(
            id=uuid.uuid4(),
            order_id=order.id,
            provider_transaction_reference=f"MANUAL-{order.id}",
            amount_kobo=order.total_amount_kobo,
            sender_account_name=order.offline_sender_name,
            bank_session_id=order.offline_transfer_session_id,
            raw_payload={
                "note": body.note,
                "confirmed_by_owner_id": str(approver.id),
                "payment_method": order.payment_method.value,
                "payment_reference": order.payment_reference,
            },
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
            "payment_method": order.payment_method.value,
            "previous_status": previous.value,
            "offline_sender_name": order.offline_sender_name,
            "payment_reference": order.payment_reference,
            "cashier_id": str(order.staff_id),
            "note": body.note,
        },
    )
    await db.commit()
    publish("order_updated", {"order_id": str(order.id), "status": "COMPLETED", "via": "OWNER_CONFIRMED"})
    return OverrideResult(order_id=order.id, status=order.status.value, approved_by_owner_id=approver.id)


@router.post("/orders/{order_id}/void", response_model=OverrideResult)
async def void_order(order_id: uuid.UUID, body: VoidOrderIn, db: DbSession, user: CurrentUser) -> OverrideResult:
    """Void an UNPAID order. Packs become SPOILED, or go back on the shelf when `return_to_shelf` is set
    (the food is still sealed in the shop). Either way the owner's PIN is needed and the action is audited."""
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
        if pack.status is not QRPackStatus.RESERVED:
            continue
        if body.return_to_shelf:
            pack.status = QRPackStatus.PRINTED
            pack.reserved_by_staff_id = None
            pack.reserved_at = None
            pack.order_id = None
        else:
            pack.status = QRPackStatus.SPOILED
            pack.spoiled_at = now
    if body.return_to_shelf:
        await db.execute(
            update(OrderItem)
            .where(OrderItem.order_id == order.id)
            .values(released_at=now)
            .execution_options(synchronize_session=False)
        )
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
            "returned_to_shelf": body.return_to_shelf,
            "cashier_id": str(order.staff_id),
        },
    )
    await db.commit()
    publish("order_voided", {"order_id": str(order.id), "returned_to_shelf": body.return_to_shelf})
    notify_owner(
        f"❌ Order voided: ₦{format_naira(order.total_amount_kobo)} {METHOD_LABEL[order.payment_method]}\n"
        f"By: {user.full_name} — reason: {body.reason}\n"
        f"Packs: {'back on shelf' if body.return_to_shelf else 'spoiled'} ({', '.join(p.code for p in packs)})"
    )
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
    publish("pack_spoiled", {"code": pack.code, "by": user.full_name})
    notify_owner(f"🗑 Pack {pack.code} marked spoiled by {user.full_name} — reason: {body.reason}")
    return OverrideResult(pack_code=pack.code, status=pack.status.value, approved_by_owner_id=approver.id)


# --------------------------------------------------------------------------- delivery apps (owner side)
@router.get("/order-sources", response_model=list[OrderSourceOut])
async def all_order_sources(db: DbSession, owner: OwnerUser) -> list[OrderSourceOut]:
    """Every source including disabled ones, so the owner can switch an app back on."""
    rows = (await db.execute(select(OrderSource).order_by(OrderSource.is_platform, OrderSource.name))).scalars()
    return [OrderSourceOut(code=r.code, name=r.name, is_platform=r.is_platform, is_active=r.is_active) for r in rows]


@router.post("/order-sources/{code}/active", response_model=OrderSourceOut)
async def set_order_source_active(code: str, body: OrderSourceActiveIn, db: DbSession, owner: OwnerUser) -> OrderSourceOut:
    source = (await db.execute(select(OrderSource).where(OrderSource.code == code.upper()))).scalar_one_or_none()
    if source is None:
        raise _err(status.HTTP_404_NOT_FOUND, "SOURCE_NOT_FOUND", "Unknown order source")
    if source.code in ("WALK_IN", "PHONE_ORDER") and not body.active:
        raise _err(status.HTTP_409_CONFLICT, "SOURCE_REQUIRED", "Walk-in and phone orders cannot be disabled")
    source.is_active = body.active
    await write_audit(
        db,
        action=AuditAction.ORDER_SOURCE_ADDED,
        severity=AuditSeverity.INFO,
        actor_user_id=owner.id,
        entity_type="OrderSource",
        entity_id=source.id,
        details={"code": source.code, "is_active": body.active, "changed_by": owner.full_name},
    )
    await db.commit()
    return OrderSourceOut(code=source.code, name=source.name, is_platform=source.is_platform, is_active=source.is_active)


# --------------------------------------------------------------------------- menu items
def _menu_out(i: MenuItem) -> MenuItemOut:
    return MenuItemOut(id=i.id, code=i.code, name=i.name, price_kobo=i.price_kobo, is_active=i.is_active)


@router.get("/menu-items", response_model=list[MenuItemOut])
async def all_menu_items(db: DbSession, owner: OwnerUser) -> list[MenuItemOut]:
    return [_menu_out(i) for i in (await db.execute(select(MenuItem).order_by(MenuItem.name))).scalars()]


@router.post("/menu-items", response_model=MenuItemOut, status_code=status.HTTP_201_CREATED)
async def create_menu_item(body: MenuItemCreateIn, db: DbSession, owner: OwnerUser) -> MenuItemOut:
    code = body.code.upper()
    if (await db.execute(select(MenuItem.id).where(MenuItem.code == code))).first() is not None:
        raise _err(status.HTTP_409_CONFLICT, "CODE_EXISTS", f"Code {code} is already used")
    item = MenuItem(id=uuid.uuid4(), code=code, name=body.name.strip(), price_kobo=body.price_kobo)
    db.add(item)
    await write_audit(
        db, action=AuditAction.MENU_ITEM_CHANGED, severity=AuditSeverity.INFO, actor_user_id=owner.id,
        entity_type="MenuItem", entity_id=item.id, details={"created": True, "code": code, "price_kobo": body.price_kobo},
    )
    await db.commit()
    return _menu_out(item)


@router.post("/menu-items/{item_id}", response_model=MenuItemOut)
async def update_menu_item(item_id: uuid.UUID, body: MenuItemUpdateIn, db: DbSession, owner: OwnerUser) -> MenuItemOut:
    """Rename, re-price or hide an item. A new price only applies to packs printed afterwards."""
    item = await lock_row(db, MenuItem, item_id)
    if item is None:
        raise _err(status.HTTP_404_NOT_FOUND, "ITEM_NOT_FOUND", "Unknown menu item")
    changes = body.model_dump(exclude_none=True)
    before = {k: getattr(item, k) for k in changes}
    for key, value in changes.items():
        setattr(item, key, value.strip() if isinstance(value, str) else value)
    await write_audit(
        db, action=AuditAction.MENU_ITEM_CHANGED, severity=AuditSeverity.INFO, actor_user_id=owner.id,
        entity_type="MenuItem", entity_id=item.id, details={"before": before, "after": changes},
    )
    await db.commit()
    return _menu_out(item)


# --------------------------------------------------------------------------- staff management (owner PIN)
def _is_weak_pin(pin: str) -> bool:
    digits = [int(d) for d in pin]
    steps = {b - a for a, b in zip(digits, digits[1:])}
    return len(set(pin)) == 1 or steps in ({1}, {-1})  # 0000, 1111, 1234, 4321


def _staff_out(u: User, now: object) -> StaffOut:
    return StaffOut(
        id=u.id, username=u.username, full_name=u.full_name, role=u.role, is_active=u.is_active,
        locked=u.locked_until is not None and u.locked_until > now,  # type: ignore[operator]
    )


@router.get("/staff", response_model=list[StaffOut])
async def list_staff(db: DbSession, owner: OwnerUser) -> list[StaffOut]:
    now = utcnow()
    return [_staff_out(u, now) for u in (await db.execute(select(User).order_by(User.role, User.username))).scalars()]


@router.post("/staff", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
async def create_staff(body: StaffCreateIn, db: DbSession, owner: OwnerUser) -> StaffOut:
    """Create a CASHIER account (never an owner). Needs the owner's PIN."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    if _is_weak_pin(body.pin):
        raise _err(status.HTTP_422_UNPROCESSABLE_ENTITY, "WEAK_PIN", "Choose a PIN that is not repeated or in sequence")
    if (await db.execute(select(User.id).where(User.username == body.username))).first() is not None:
        raise _err(status.HTTP_409_CONFLICT, "USERNAME_TAKEN", "That username is taken")
    user = User(id=uuid.uuid4(), username=body.username, full_name=body.full_name.strip(), role=UserRole.STAFF, pin_hash=hash_pin(body.pin))
    db.add(user)
    await write_audit(
        db, action=AuditAction.STAFF_CREATED, severity=AuditSeverity.WARNING, actor_user_id=owner.id,
        approved_by_owner_id=approver.id, entity_type="User", entity_id=user.id,
        details={"username": user.username, "full_name": user.full_name},
    )
    await db.commit()
    return _staff_out(user, utcnow())


async def _get_staff(db: DbSession, staff_id: uuid.UUID) -> User:
    user = await lock_row(db, User, staff_id)
    if user is None or user.role is not UserRole.STAFF:
        raise _err(status.HTTP_404_NOT_FOUND, "STAFF_NOT_FOUND", "Unknown cashier")
    return user


@router.post("/staff/{staff_id}/reset-pin", response_model=StaffOut)
async def reset_staff_pin(staff_id: uuid.UUID, body: StaffResetPinIn, db: DbSession, owner: OwnerUser) -> StaffOut:
    """New PIN for a cashier: also unlocks the account and ends their sessions."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    if _is_weak_pin(body.new_pin):
        raise _err(status.HTTP_422_UNPROCESSABLE_ENTITY, "WEAK_PIN", "Choose a PIN that is not repeated or in sequence")
    user = await _get_staff(db, staff_id)
    now = utcnow()
    user.pin_hash = hash_pin(body.new_pin)
    user.failed_pin_attempts = 0
    user.locked_until = None
    user.override_failed_attempts = 0
    user.override_locked_until = None
    await db.execute(
        update(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)).values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    await write_audit(
        db, action=AuditAction.STAFF_UPDATED, severity=AuditSeverity.WARNING, actor_user_id=owner.id,
        approved_by_owner_id=approver.id, entity_type="User", entity_id=user.id, details={"change": "pin_reset"},
    )
    await db.commit()
    return _staff_out(user, now)


@router.post("/staff/{staff_id}/active", response_model=StaffOut)
async def set_staff_active(staff_id: uuid.UUID, body: StaffActiveIn, db: DbSession, owner: OwnerUser) -> StaffOut:
    """Deactivate (or re-activate) a cashier. Deactivating ends their sessions at once."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    user = await _get_staff(db, staff_id)
    now = utcnow()
    user.is_active = body.active
    if not body.active:
        await db.execute(
            update(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)).values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )
    await write_audit(
        db, action=AuditAction.STAFF_UPDATED, severity=AuditSeverity.WARNING, actor_user_id=owner.id,
        approved_by_owner_id=approver.id, entity_type="User", entity_id=user.id, details={"is_active": body.active},
    )
    await db.commit()
    return _staff_out(user, now)


# --------------------------------------------------------------------------- shop settings (owner PIN)
@router.get("/settings", response_model=OpeningFloatOut)
async def read_settings(db: DbSession, owner: OwnerUser) -> OpeningFloatOut:
    return OpeningFloatOut(opening_float_kobo=await get_opening_float(db))


@router.post("/settings", response_model=OpeningFloatOut)
async def change_settings(body: ShopSettingsIn, db: DbSession, owner: OwnerUser) -> OpeningFloatOut:
    """Set the till float every new shift starts with. Needs the owner's PIN and is audited."""
    approver = await verify_owner_override(db, owner, body.owner_pin)
    before = await get_opening_float(db)
    await set_opening_float(db, body.opening_float_kobo)
    await write_audit(
        db, action=AuditAction.SETTINGS_CHANGED, severity=AuditSeverity.WARNING, actor_user_id=owner.id,
        approved_by_owner_id=approver.id, entity_type="ShopSettings", entity_id="1",
        details={"opening_float_kobo": {"before": before, "after": body.opening_float_kobo}},
    )
    await db.commit()
    return OpeningFloatOut(opening_float_kobo=body.opening_float_kobo)


# --------------------------------------------------------------------------- change my username / PIN (code -> Telegram bot)
@router.post("/credential-reset", response_model=CredentialResetOut)
async def start_credential_reset(body: CredentialResetIn, db: DbSession, owner: OwnerUser) -> CredentialResetOut:
    """Make a 6-digit code the owner then sends to the Telegram bot, which asks for the new username or PIN."""
    settings = get_settings()
    if not (settings.telegram_bot_token.get_secret_value() and settings.telegram_owner_chat_id.strip()):
        raise _err(status.HTTP_409_CONFLICT, "TELEGRAM_NOT_SET_UP", "The Telegram bot is not set up yet")
    approver = await verify_owner_override(db, owner, body.owner_pin)
    now = utcnow()
    code = credential_reset.start(owner.id, credential_reset.Change(body.change), now)
    await write_audit(
        db, action=AuditAction.CREDENTIAL_RESET_REQUESTED, severity=AuditSeverity.WARNING, actor_user_id=owner.id,
        approved_by_owner_id=approver.id, entity_type="User", entity_id=owner.id, details={"change": body.change},
    )
    await db.commit()
    notify_owner(f"🔐 A code to change the owner {body.change.lower()} was just requested in the app. If this was not you, send /cancel.")
    return CredentialResetOut(code=code, expires_in_seconds=int(credential_reset.CODE_TTL.total_seconds()))
