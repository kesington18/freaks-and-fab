"""POS endpoints: shifts, pack scanning, offline order sync, QR batch printing."""

import logging
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.deps import CurrentUser, DbSession, OwnerUser
from app.models import (
    AuditAction,
    AuditSeverity,
    AuthSession,
    Expense,
    MenuItem,
    Order,
    OrderSource,
    OrderItem,
    OrderStatus,
    PaymentMethod,
    QRPack,
    QRPackStatus,
    ShiftSession,
    ShiftStatus,
    utcnow,
)
from app.schemas import (
    BlindCloseIn,
    BlindCloseOut,
    CatalogOut,
    CatalogPack,
    MenuItemOut,
    OpeningFloatOut,
    OrderSourceCreateIn,
    OrderSourceOut,
    ShiftCurrentOut,
    OrderSyncBatchIn,
    OrderSyncBatchOut,
    OrderSyncIn,
    OrderSyncResult,
    QRBatchCreateIn,
    ScanPackRequest,
    ScanPackResponse,
    ShiftOpenIn,
    ShiftOpenOut,
)
from app.security import normalize_ng_phone
from app.services.announce import announce_order_created
from app.services.audit import write_audit
from app.services.events import publish
from app.services.moniepoint_reconciler import reconcile_offline_order
from app.services.notifier import notify_owner
from app.services.orders import complete_order, upsert_customer
from app.services.settings_store import get_opening_float
from app.services.qr_generator import LabelSpec, QRGenerationError, generate_qr_batch, render_labels_pdf
from app.services.sources import slugify_code

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/pos", tags=["pos"])
shifts_router = APIRouter(prefix="/shifts", tags=["shifts"])

CLOCK_SKEW = timedelta(minutes=5)


def _conflict(code: str, message: str, status_code: int = status.HTTP_409_CONFLICT) -> HTTPException:
    return HTTPException(status_code, detail={"code": code, "message": message})


async def _get_open_shift(db: DbSession, staff_id: uuid.UUID) -> ShiftSession | None:
    return (
        await db.execute(
            select(ShiftSession).where(ShiftSession.staff_id == staff_id, ShiftSession.status == ShiftStatus.OPEN)
        )
    ).scalar_one_or_none()


# =========================================================================== shifts
@shifts_router.post("/open", response_model=ShiftOpenOut, status_code=status.HTTP_201_CREATED)
async def open_shift(db: DbSession, user: CurrentUser, body: ShiftOpenIn | None = None) -> ShiftOpenOut:
    """Opens the caller's shift with the owner's till float. The cashier cannot choose the opening cash."""
    shift = ShiftSession(
        id=uuid.uuid4(), staff_id=user.id, opening_cash_kobo=await get_opening_float(db), opened_at=utcnow()
    )
    db.add(shift)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict("SHIFT_ALREADY_OPEN", "You already have an open shift") from None
    return ShiftOpenOut(shift_id=shift.id, opened_at=shift.opened_at, opening_cash_kobo=shift.opening_cash_kobo)


@shifts_router.get("/opening-float", response_model=OpeningFloatOut)
async def opening_float(db: DbSession, user: CurrentUser) -> OpeningFloatOut:
    """What the till should contain when a shift starts (set by the owner)."""
    return OpeningFloatOut(opening_float_kobo=await get_opening_float(db))


@shifts_router.get("/current", response_model=ShiftCurrentOut)
async def current_shift(db: DbSession, user: CurrentUser) -> ShiftCurrentOut:
    """The caller's open shift. Deliberately returns no expected totals (blind close)."""
    shift = await _get_open_shift(db, user.id)
    if shift is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"code": "NO_OPEN_SHIFT", "message": "No open shift"})
    return ShiftCurrentOut(shift_id=shift.id, opened_at=shift.opened_at, opening_cash_kobo=shift.opening_cash_kobo)


@shifts_router.post("/blind-close", response_model=BlindCloseOut)
async def blind_close(body: BlindCloseIn, db: DbSession, user: CurrentUser) -> BlindCloseOut:
    """Blind shift close.

    The staff member's PHYSICAL cash and remaining pack count are written to the shift first; only
    then are the system's expected totals computed and returned. No other endpoint exposes
    expected cash / pack totals for an open shift.
    """
    settings = get_settings()
    shift = (
        await db.execute(
            select(ShiftSession)
            .where(ShiftSession.staff_id == user.id, ShiftSession.status == ShiftStatus.OPEN)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if shift is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"code": "NO_OPEN_SHIFT", "message": "No open shift"})

    now = utcnow()
    # 1) record the blind inputs
    shift.closing_cash_kobo = body.physical_cash_kobo
    shift.physical_pack_count = body.physical_pack_count
    shift.notes = body.notes
    await db.flush()

    # 2) only now derive the expected figures
    cash_sales = (
        await db.execute(
            select(func.coalesce(func.sum(Order.total_amount_kobo), 0)).where(
                Order.shift_session_id == shift.id,
                Order.payment_method == PaymentMethod.CASH,
                Order.status == OrderStatus.COMPLETED,
            )
        )
    ).scalar_one()
    till_expenses = (
        await db.execute(
            select(func.coalesce(func.sum(Expense.amount_kobo), 0)).where(
                Expense.shift_session_id == shift.id, Expense.paid_from_till.is_(True)
            )
        )
    ).scalar_one()
    # Unsold, still-physical stock = PRINTED packs (RESERVED packs have left the shelf).
    expected_packs = (
        await db.execute(select(func.count()).select_from(QRPack).where(QRPack.status == QRPackStatus.PRINTED))
    ).scalar_one()
    unverified_total = (
        await db.execute(
            select(func.coalesce(func.sum(Order.total_amount_kobo), 0)).where(
                Order.shift_session_id == shift.id, Order.status == OrderStatus.UNVERIFIED_DISCREPANCY
            )
        )
    ).scalar_one()
    pending_total = (
        await db.execute(
            select(func.coalesce(func.sum(Order.total_amount_kobo), 0)).where(
                Order.shift_session_id == shift.id,
                Order.status.in_([OrderStatus.PENDING_PAYMENT, OrderStatus.PENDING_SYNC_VERIFICATION]),
            )
        )
    ).scalar_one()

    expected_cash = shift.opening_cash_kobo + int(cash_sales) - int(till_expenses)
    cash_variance = body.physical_cash_kobo - expected_cash
    pack_variance = body.physical_pack_count - int(expected_packs)

    shift.expected_cash_kobo = expected_cash
    shift.cash_variance_kobo = cash_variance
    shift.expected_pack_count = int(expected_packs)
    shift.pack_variance = pack_variance
    shift.unverified_offline_transfer_total_kobo = int(unverified_total)  # self-heal the counter
    shift.has_cash_variance = abs(cash_variance) > settings.cash_variance_tolerance_kobo
    shift.has_pack_variance = pack_variance != 0
    shift.has_unverified_transfers = int(unverified_total) > 0
    shift.status = ShiftStatus.CLOSED
    shift.closed_at = now

    if shift.has_cash_variance or shift.has_pack_variance or shift.has_unverified_transfers:
        await write_audit(
            db,
            action=AuditAction.SHIFT_VARIANCE,
            severity=AuditSeverity.HIGH if (shift.has_cash_variance or shift.has_unverified_transfers) else AuditSeverity.WARNING,
            actor_user_id=user.id,
            entity_type="ShiftSession",
            entity_id=shift.id,
            details={
                "cash_variance_kobo": cash_variance,
                "pack_variance": pack_variance,
                "unverified_offline_transfer_total_kobo": int(unverified_total),
                "pending_offline_transfer_total_kobo": int(pending_total),
            },
        )
    # The shift is over: end this cashier's sessions so a forgotten tablet cannot keep selling.
    await db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()

    return BlindCloseOut(
        shift_id=shift.id,
        closed_at=now,
        expected_cash_kobo=expected_cash,
        physical_cash_kobo=body.physical_cash_kobo,
        cash_variance_kobo=cash_variance,
        expected_pack_count=int(expected_packs),
        physical_pack_count=body.physical_pack_count,
        pack_variance=pack_variance,
        unverified_offline_transfer_total_kobo=int(unverified_total),
        pending_offline_transfer_total_kobo=int(pending_total),
        has_cash_variance=shift.has_cash_variance,
        has_pack_variance=shift.has_pack_variance,
        has_unverified_transfers=shift.has_unverified_transfers,
    )


# =========================================================================== scan
@router.post("/scan-pack", response_model=ScanPackResponse)
async def scan_pack(body: ScanPackRequest, db: DbSession, user: CurrentUser) -> ScanPackResponse:
    """Atomically reserve a PRINTED pack. SELECT ... FOR UPDATE makes simultaneous scans of the
    same code serialise: the second scanner waits, then sees RESERVED/SOLD and gets a 409."""
    staff_id = user.id
    if await _get_open_shift(db, staff_id) is None:
        raise _conflict("NO_OPEN_SHIFT", "Open a shift before scanning packs")

    row = (
        await db.execute(
            select(QRPack, MenuItem.name)
            .join(MenuItem, MenuItem.id == QRPack.menu_item_id)
            .where(QRPack.code == body.code)
            .with_for_update(of=QRPack)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"code": "PACK_NOT_FOUND", "message": "Unknown pack code"})
    pack, item_name = row

    if pack.status is QRPackStatus.SOLD:
        await write_audit(
            db,
            action=AuditAction.SOLD_PACK_RESCAN,
            severity=AuditSeverity.HIGH,
            actor_user_id=staff_id,
            entity_type="QRPack",
            entity_id=pack.id,
            details={"code": pack.code, "sold_at": pack.sold_at.isoformat() if pack.sold_at else None},
        )
        await db.commit()
        raise _conflict("PACK_ALREADY_SOLD", "This pack has already been sold")
    if pack.status is QRPackStatus.SPOILED:
        raise _conflict("PACK_SPOILED", "This pack was marked spoiled")
    if pack.status is QRPackStatus.RESERVED:
        if pack.reserved_by_staff_id == staff_id:  # idempotent re-scan by the same cashier
            await db.commit()
        else:
            await db.commit()
            raise _conflict("PACK_ALREADY_RESERVED", "This pack is reserved by another sale")
    else:
        pack.status = QRPackStatus.RESERVED
        pack.reserved_by_staff_id = staff_id
        pack.reserved_at = utcnow()
        await db.commit()

    return ScanPackResponse(
        code=pack.code,
        status=pack.status,
        menu_item_id=pack.menu_item_id,
        menu_item_name=item_name,
        price_kobo=pack.price_kobo,
        reserved_at=pack.reserved_at,
    )


# =========================================================================== menu & order sources
@router.get("/menu-items", response_model=list[MenuItemOut])
async def menu_items(db: DbSession, user: CurrentUser) -> list[MenuItemOut]:
    rows = (await db.execute(select(MenuItem).where(MenuItem.is_active.is_(True)).order_by(MenuItem.name))).scalars()
    return [MenuItemOut(id=i.id, code=i.code, name=i.name, price_kobo=i.price_kobo, is_active=i.is_active) for i in rows]


@router.get("/order-sources", response_model=list[OrderSourceOut])
async def order_sources(db: DbSession, user: CurrentUser) -> list[OrderSourceOut]:
    """Active order sources (walk-in, phone, delivery apps); the tablet caches this list for offline use."""
    rows = (
        await db.execute(
            select(OrderSource).where(OrderSource.is_active.is_(True)).order_by(OrderSource.is_platform, OrderSource.name)
        )
    ).scalars()
    return [OrderSourceOut(code=r.code, name=r.name, is_platform=r.is_platform, is_active=r.is_active) for r in rows]


@router.post("/order-sources", response_model=OrderSourceOut, status_code=status.HTTP_201_CREATED)
async def add_order_source(body: OrderSourceCreateIn, db: DbSession, user: CurrentUser) -> OrderSourceOut:
    """Staff or owner adds a new delivery app. The owner is notified and can disable it again."""
    name = " ".join(body.name.split())
    code = slugify_code(name)
    if len(code) < 2:
        raise _conflict("INVALID_NAME", "Use letters or digits in the app name", status.HTTP_422_UNPROCESSABLE_ENTITY)
    existing = (await db.execute(select(OrderSource).where(OrderSource.code == code))).scalar_one_or_none()
    if existing is not None:
        if existing.is_active:
            raise _conflict("SOURCE_EXISTS", f"{existing.name} is already in the list")
        raise _conflict("SOURCE_DISABLED", f"{existing.name} was disabled by the owner; ask the owner to enable it")
    source = OrderSource(id=uuid.uuid4(), code=code, name=name, is_platform=True, added_by_id=user.id)
    db.add(source)
    await write_audit(
        db,
        action=AuditAction.ORDER_SOURCE_ADDED,
        severity=AuditSeverity.INFO,
        actor_user_id=user.id,
        entity_type="OrderSource",
        entity_id=source.id,
        details={"code": code, "name": name, "added_by": user.full_name, "role": user.role.value},
    )
    await db.commit()
    publish("order_source_added", {"code": code, "name": name, "added_by": user.full_name})
    notify_owner(f"🆕 New delivery app added: {name} (by {user.full_name}). Disable it in the app if it is wrong.")
    return OrderSourceOut(code=code, name=name, is_platform=True, is_active=True)


# =========================================================================== offline catalogue
CATALOG_LIMIT = 5000


@router.get("/packs/catalog", response_model=CatalogOut)
async def pack_catalog(db: DbSession, user: CurrentUser) -> CatalogOut:
    """PRINTED (unsold, unreserved) packs the tablet caches in IndexedDB so scanning works offline.
    Conflicts with other tablets are settled at sync time by the pack row locks."""
    rows = (
        await db.execute(
            select(QRPack.code, QRPack.menu_item_id, MenuItem.name, QRPack.price_kobo)
            .join(MenuItem, MenuItem.id == QRPack.menu_item_id)
            .where(QRPack.status == QRPackStatus.PRINTED)
            .order_by(QRPack.code)
            .limit(CATALOG_LIMIT + 1)
        )
    ).all()
    return CatalogOut(
        generated_at=utcnow(),
        truncated=len(rows) > CATALOG_LIMIT,
        packs=[
            CatalogPack(code=c, menu_item_id=mid, menu_item_name=name, price_kobo=price)
            for c, mid, name, price in rows[:CATALOG_LIMIT]
        ],
    )


# =========================================================================== order sync
class OrderRejected(Exception):
    def __init__(self, code: str, detail: str, *, audit: bool = False) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.audit = audit


async def _find_shift_for(db: DbSession, staff_id: uuid.UUID, at: datetime) -> ShiftSession | None:
    return (
        await db.execute(
            select(ShiftSession)
            .where(
                ShiftSession.staff_id == staff_id,
                ShiftSession.opened_at <= at + CLOCK_SKEW,
                or_(ShiftSession.closed_at.is_(None), ShiftSession.closed_at >= at - CLOCK_SKEW),
            )
            .order_by(ShiftSession.opened_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _create_order(
    db: DbSession, staff_id: uuid.UUID, payload: OrderSyncIn, now: datetime, warnings: list[str]
) -> Order:
    """Runs inside a SAVEPOINT; raises OrderRejected to roll the whole order back."""
    created_at = min(payload.created_at, now)  # a device clock in the future cannot back-date/forward-date
    shift = await _find_shift_for(db, staff_id, created_at)
    if shift is None:
        raise OrderRejected("NO_SHIFT_FOR_ORDER", "No shift was open for this staff member at the time of sale")

    source = (
        await db.execute(select(OrderSource).where(OrderSource.code == payload.order_source))
    ).scalar_one_or_none()
    if source is None or not source.is_active:
        raise OrderRejected("UNKNOWN_SOURCE", f"Order source {payload.order_source} is not in the list")
    if source.is_platform != (payload.payment_method is PaymentMethod.PLATFORM):
        raise OrderRejected(
            "SOURCE_PAYMENT_MISMATCH",
            "Delivery-app orders must be paid as PLATFORM, and PLATFORM payments need a delivery-app source",
        )

    codes = sorted(item.pack_code for item in payload.items)  # deterministic lock order
    packs = (
        (await db.execute(select(QRPack).where(QRPack.code.in_(codes)).order_by(QRPack.code).with_for_update()))
        .scalars()
        .all()
    )
    found = {p.code for p in packs}
    if found != set(codes):
        raise OrderRejected("PACK_NOT_FOUND", f"Unknown pack codes: {sorted(set(codes) - found)}")

    for pack in packs:
        if pack.status in (QRPackStatus.SOLD, QRPackStatus.SPOILED):
            raise OrderRejected("PACK_UNAVAILABLE", f"{pack.code} is {pack.status.value}", audit=True)
        if pack.order_id is not None or (
            pack.status is QRPackStatus.RESERVED and pack.reserved_by_staff_id != staff_id
        ):
            raise OrderRejected("PACK_CONFLICT", f"{pack.code} is already part of another sale", audit=True)

    total = sum(p.price_kobo for p in packs)  # server-side prices only
    if total != payload.total_amount_kobo:
        raise OrderRejected("TOTAL_MISMATCH", f"Order total {payload.total_amount_kobo} != server total {total}")

    customer_id: uuid.UUID | None = None
    if payload.customer_phone:
        try:
            customer_id = await upsert_customer(db, normalize_ng_phone(payload.customer_phone), payload.customer_name)
        except ValueError:
            warnings.append("INVALID_CUSTOMER_PHONE")

    order = Order(
        id=uuid.uuid4(),
        client_event_id=payload.client_event_id,
        staff_id=staff_id,
        shift_session_id=shift.id,
        customer_id=customer_id,
        payment_method=payload.payment_method,
        status=OrderStatus.PENDING_PAYMENT,
        total_amount_kobo=total,
        is_offline=payload.is_offline,
        offline_sender_name=payload.offline_sender_name,
        offline_transfer_session_id=payload.offline_transfer_session_id,
        payment_reference=payload.payment_reference,
        order_source=payload.order_source,
        external_order_ref=payload.external_order_ref,
        customer_name=payload.customer_name,
        created_at=created_at,
        synced_at=now,
    )
    db.add(order)
    await db.flush()

    for pack in packs:
        db.add(
            OrderItem(
                id=uuid.uuid4(),
                order_id=order.id,
                menu_item_id=pack.menu_item_id,
                qr_pack_id=pack.id,
                unit_price_kobo=pack.price_kobo,
            )
        )
        pack.order_id = order.id
        if pack.status is QRPackStatus.PRINTED:  # offline scans never reached the server
            pack.status = QRPackStatus.RESERVED
            pack.reserved_by_staff_id = staff_id
            pack.reserved_at = now
    await db.flush()

    if payload.payment_method is PaymentMethod.BANK_TRANSFER:
        order.status = (
            OrderStatus.PENDING_SYNC_VERIFICATION if payload.is_offline else OrderStatus.PENDING_PAYMENT
        )
    elif payload.payment_method is PaymentMethod.POS_CARD:
        order.status = OrderStatus.PENDING_PAYMENT  # the owner confirms the terminal's alert
    else:  # CASH, and delivery-app (PLATFORM) orders which the platform settles later
        await complete_order(db, order, now=now)
    await db.flush()
    return order


async def _process_one(
    db: DbSession, staff_id: uuid.UUID, staff_name: str, raw: dict[str, object], now: datetime
) -> tuple[OrderSyncResult, Order | None, bool]:
    """Returns (result, order, needs_reconcile)."""
    raw_event_id = raw.get("client_event_id")
    event_id = raw_event_id if isinstance(raw_event_id, str) else None

    try:
        payload = OrderSyncIn.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"]) or "order"
        return (
            OrderSyncResult(
                client_event_id=event_id,
                outcome="REJECTED",
                error_code="INVALID_PAYLOAD",
                detail=f"{loc}: {first['msg']}",
            ),
            None,
            False,
        )

    async def _existing() -> Order | None:
        return (
            await db.execute(select(Order).where(Order.client_event_id == payload.client_event_id))
        ).scalar_one_or_none()

    def _duplicate(order: Order) -> tuple[OrderSyncResult, Order | None, bool]:
        if order.staff_id != staff_id:
            return (
                OrderSyncResult(
                    client_event_id=payload.client_event_id,
                    outcome="REJECTED",
                    error_code="EVENT_ID_CONFLICT",
                    detail="client_event_id belongs to another staff member",
                ),
                None,
                False,
            )
        result = OrderSyncResult(
            client_event_id=payload.client_event_id, outcome="DUPLICATE", order_id=order.id, status=order.status
        )
        return result, order, order.status is OrderStatus.PENDING_SYNC_VERIFICATION

    existing = await _existing()
    if existing is not None:
        return _duplicate(existing)

    warnings: list[str] = []
    try:
        async with db.begin_nested():
            order = await _create_order(db, staff_id, payload, now, warnings)
    except OrderRejected as exc:
        if exc.audit:
            await write_audit(
                db,
                action=AuditAction.OFFLINE_ORDER_REJECTED,
                severity=AuditSeverity.HIGH,
                actor_user_id=staff_id,
                entity_type="Order",
                entity_id=payload.client_event_id,
                details={
                    "code": exc.code,
                    "detail": exc.detail,
                    "pack_codes": [i.pack_code for i in payload.items],
                    "total_amount_kobo": payload.total_amount_kobo,
                    "payment_method": payload.payment_method.value,
                    "offline_sender_name": payload.offline_sender_name,
                    "offline_transfer_session_id": payload.offline_transfer_session_id,
                },
            )
        await db.commit()
        return (
            OrderSyncResult(
                client_event_id=payload.client_event_id, outcome="REJECTED", error_code=exc.code, detail=exc.detail
            ),
            None,
            False,
        )
    except IntegrityError:
        await db.rollback()
        raced = await _existing()  # concurrent retry of the same client_event_id
        if raced is not None:
            return _duplicate(raced)
        return (
            OrderSyncResult(
                client_event_id=payload.client_event_id,
                outcome="REJECTED",
                error_code="INTEGRITY_ERROR",
                detail="Order could not be stored; retry later",
            ),
            None,
            False,
        )

    await db.commit()
    announce_order_created(order, staff_name)
    result = OrderSyncResult(
        client_event_id=payload.client_event_id,
        outcome="CREATED",
        order_id=order.id,
        status=order.status,
        warnings=warnings,
    )
    return result, order, order.status is OrderStatus.PENDING_SYNC_VERIFICATION


@router.post("/orders/sync", response_model=OrderSyncBatchOut)
async def sync_orders(body: OrderSyncBatchIn, db: DbSession, user: CurrentUser) -> OrderSyncBatchOut:
    """Idempotent batch sync of the offline IndexedDB queue (keyed by `client_event_id`).

    Each order is processed in its own SAVEPOINT/commit, so one bad order never blocks the rest.
    Offline BANK_TRANSFER orders are then reconciled against Moniepoint/Monnify right away
    (no database locks are held during the provider call).
    """
    staff_id = user.id
    staff_name = user.full_name
    now = utcnow()
    results: list[OrderSyncResult] = []
    to_reconcile: list[tuple[int, Order]] = []

    for raw in body.orders:
        result, order, needs_reconcile = await _process_one(db, staff_id, staff_name, raw, now)
        results.append(result)
        if order is not None and needs_reconcile:
            to_reconcile.append((len(results) - 1, order))

    if not get_settings().payment_gateway_enabled:
        # No gateway: transfers stay pending until the owner confirms them with their PIN.
        for index, _order in to_reconcile:
            results[index].reconcile_outcome = "GATEWAY_DISABLED"
        to_reconcile = []

    for index, order in to_reconcile:
        try:
            outcome = await reconcile_offline_order(db, order, now=now)
        except Exception:  # noqa: BLE001 - sync result must still be returned
            logger.exception("reconciliation failed for order %s", order.id)
            await db.rollback()
            continue
        results[index].reconcile_outcome = outcome.value
        results[index].status = order.status

    return OrderSyncBatchOut(results=results)


# =========================================================================== QR batches (owner)
def _pdf_response(pdf: bytes, batch_id: uuid.UUID, filename: str, status_code: int = status.HTTP_200_OK) -> Response:
    # A returned Response bypasses the decorator's status_code, so it is set explicitly here.
    return Response(
        content=pdf,
        status_code=status_code,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-QR-Batch-Id": str(batch_id),
        },
    )


@router.post("/qr-batches", status_code=status.HTTP_201_CREATED)
async def create_qr_batch(body: QRBatchCreateIn, db: DbSession, owner: OwnerUser) -> Response:
    """Generate serialized packs and return the 40x30 mm label PDF (print at 100 % scale)."""
    try:
        generated = await generate_qr_batch(
            db, menu_item_id=body.menu_item_id, quantity=body.quantity, created_by_id=owner.id
        )
    except QRGenerationError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None
    pdf = await run_in_threadpool(render_labels_pdf, generated.labels())
    return _pdf_response(
        pdf, generated.batch.id, f"labels-{generated.packs[0].code}.pdf", status.HTTP_201_CREATED
    )


@router.get("/qr-batches/{batch_id}/pdf")
async def reprint_qr_batch(batch_id: uuid.UUID, db: DbSession, owner: OwnerUser) -> Response:
    """Re-print labels of a batch that are still PRINTED (e.g. a damaged roll). Audited."""
    rows = (
        await db.execute(
            select(QRPack, MenuItem.name)
            .join(MenuItem, MenuItem.id == QRPack.menu_item_id)
            .where(QRPack.batch_id == batch_id, QRPack.status == QRPackStatus.PRINTED)
            .order_by(QRPack.sequence)
        )
    ).all()
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No printable packs in this batch")
    await write_audit(
        db,
        action=AuditAction.QR_BATCH_REPRINTED,
        severity=AuditSeverity.WARNING,
        actor_user_id=owner.id,
        entity_type="QRBatch",
        entity_id=batch_id,
        details={"pack_count": len(rows)},
    )
    await db.commit()
    labels = [LabelSpec(p.code, name, p.price_kobo) for p, name in rows]
    pdf = await run_in_threadpool(render_labels_pdf, labels)
    return _pdf_response(pdf, batch_id, f"reprint-{rows[0][0].code}.pdf")
