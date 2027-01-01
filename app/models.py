"""SQLAlchemy 2.0 (async-ready) models for freaks-and-fab.

Money is always stored as integer kobo (BigInteger). Timestamps are timezone-aware UTC.

Row locking: use `lock_row()` / `lock_pack_by_code()` (SELECT ... FOR UPDATE) before changing
QRPack, Order or ShiftSession state. Always lock multiple rows in a deterministic order
(e.g. sorted by code) to avoid deadlocks.
"""

import enum
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    func,
    select,
    text,
    true,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- enums
class UserRole(enum.StrEnum):
    OWNER = "OWNER"
    STAFF = "STAFF"


class ShiftStatus(enum.StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


class InventoryCategory(enum.StrEnum):
    RAW_INGREDIENT = "RAW_INGREDIENT"
    TAKEAWAY_PACK = "TAKEAWAY_PACK"


class QRPackStatus(enum.StrEnum):
    PRINTED = "PRINTED"
    RESERVED = "RESERVED"
    SOLD = "SOLD"
    SPOILED = "SPOILED"


class PaymentMethod(enum.StrEnum):
    CASH = "CASH"
    POS_CARD = "POS_CARD"
    BANK_TRANSFER = "BANK_TRANSFER"
    PLATFORM = "PLATFORM"  # paid by a delivery app, settled to the shop by the platform later


class OrderStatus(enum.StrEnum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PENDING_SYNC_VERIFICATION = "PENDING_SYNC_VERIFICATION"
    COMPLETED = "COMPLETED"
    UNVERIFIED_DISCREPANCY = "UNVERIFIED_DISCREPANCY"
    VOIDED = "VOIDED"  # owner-PIN void of an unpaid order (its packs become SPOILED)


class VerificationSource(enum.StrEnum):
    WEBHOOK = "WEBHOOK"
    RECONCILED_POLL = "RECONCILED_POLL"
    MANUAL_OWNER = "MANUAL_OWNER"  # owner confirmed the transfer with their PIN


class AuditSeverity(enum.StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class AuditAction(enum.StrEnum):
    VOID = "VOID"
    OWNER_PIN_OVERRIDE = "OWNER_PIN_OVERRIDE"
    PACK_SPOILED = "PACK_SPOILED"
    SOLD_PACK_RESCAN = "SOLD_PACK_RESCAN"
    PACK_STATE_ANOMALY = "PACK_STATE_ANOMALY"
    QR_BATCH_REPRINTED = "QR_BATCH_REPRINTED"
    OFFLINE_ORDER_REJECTED = "OFFLINE_ORDER_REJECTED"
    OFFLINE_TRANSFER_RECONCILED = "OFFLINE_TRANSFER_RECONCILED"
    OFFLINE_TRANSFER_UNVERIFIED = "OFFLINE_TRANSFER_UNVERIFIED"
    DISCREPANCY_RESOLVED = "DISCREPANCY_RESOLVED"
    WEBHOOK_UNMATCHED = "WEBHOOK_UNMATCHED"
    SHIFT_VARIANCE = "SHIFT_VARIANCE"
    OWNER_PIN_FAILED = "OWNER_PIN_FAILED"
    TRANSFER_MANUALLY_CONFIRMED = "TRANSFER_MANUALLY_CONFIRMED"
    LOGIN_LOCKED_OUT = "LOGIN_LOCKED_OUT"
    ORDER_SOURCE_ADDED = "ORDER_SOURCE_ADDED"
    STAFF_CREATED = "STAFF_CREATED"
    STAFF_UPDATED = "STAFF_UPDATED"
    MENU_ITEM_CHANGED = "MENU_ITEM_CHANGED"
    SETTINGS_CHANGED = "SETTINGS_CHANGED"
    CREDENTIAL_RESET_REQUESTED = "CREDENTIAL_RESET_REQUESTED"
    OWNER_CREDENTIALS_CHANGED = "OWNER_CREDENTIALS_CHANGED"
    TELEGRAM_RESET_FAILED = "TELEGRAM_RESET_FAILED"


def _enum(enum_cls: type[enum.Enum], name: str) -> SAEnum:
    """Portable VARCHAR-backed enum (no native PG type -> trivial Alembic migrations)."""
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        length=32,
        validate_strings=True,
        create_constraint=False,
    )


# --------------------------------------------------------------------------- base
class Base(AsyncAttrs, DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        dict[str, Any]: JSONB,
        datetime: DateTime(timezone=True),
    }


class IdMixin:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), onupdate=utcnow
    )


# --------------------------------------------------------------------------- users & shifts
class User(IdMixin, TimestampMixin, Base):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(64), unique=True)
    full_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[UserRole] = mapped_column(_enum(UserRole, "user_role"), default=UserRole.STAFF)
    pin_hash: Mapped[str] = mapped_column(String(255))  # bcrypt of the 4-digit PIN
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Login lockout (DB-backed so it survives restarts and works across workers).
    failed_pin_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Lockout for wrong *owner-PIN* attempts made by this user (spoil / void / confirm).
    override_failed_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    override_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthSession(IdMixin, Base):
    """A login session. Only the SHA-256 of the bearer token is stored."""

    __tablename__ = "auth_sessions"
    __table_args__ = (Index("ix_auth_sessions_user_active", "user_id", "revoked_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    client_label: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShiftSession(IdMixin, TimestampMixin, Base):
    __tablename__ = "shift_sessions"
    __table_args__ = (
        # At most one OPEN shift per staff member.
        Index(
            "uq_shift_sessions_one_open_per_staff",
            "staff_id",
            unique=True,
            postgresql_where=text("status = 'OPEN'"),
        ),
        CheckConstraint("unverified_offline_transfer_total_kobo >= 0", name="unverified_non_negative"),
        CheckConstraint("opening_cash_kobo >= 0", name="opening_cash_non_negative"),
    )

    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[ShiftStatus] = mapped_column(_enum(ShiftStatus, "shift_status"), default=ShiftStatus.OPEN)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    opening_cash_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    closing_cash_kobo: Mapped[int | None] = mapped_column(BigInteger)  # PHYSICAL cash declared by staff
    expected_cash_kobo: Mapped[int | None] = mapped_column(BigInteger)
    cash_variance_kobo: Mapped[int | None] = mapped_column(BigInteger)  # physical - expected

    expected_pack_count: Mapped[int | None] = mapped_column(Integer)
    physical_pack_count: Mapped[int | None] = mapped_column(Integer)
    pack_variance: Mapped[int | None] = mapped_column(Integer)  # physical - expected

    unverified_offline_transfer_total_kobo: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0"
    )
    has_cash_variance: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    has_pack_variance: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    has_unverified_transfers: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    notes: Mapped[str | None] = mapped_column(Text)


# --------------------------------------------------------------------------- shop settings
class ShopSettings(Base):
    """One row (id = 1). `opening_float_kobo` is the cash every shift starts with; only the owner can change it."""

    __tablename__ = "shop_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("opening_float_kobo >= 0", name="float_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    opening_float_kobo: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), onupdate=utcnow
    )


# --------------------------------------------------------------------------- order sources
class OrderSource(IdMixin, TimestampMixin, Base):
    """Where an order comes from: walk-in, phone, or a delivery app. Staff/owner can add apps in the shop."""

    __tablename__ = "order_sources"

    code: Mapped[str] = mapped_column(String(32), unique=True)  # e.g. CHOWDECK
    name: Mapped[str] = mapped_column(String(60))
    is_platform: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())  # paid by the app
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


# --------------------------------------------------------------------------- catalogue & stock
class MenuItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "menu_items"
    __table_args__ = (CheckConstraint("price_kobo > 0", name="price_positive"),)

    code: Mapped[str] = mapped_column(String(8), unique=True)  # e.g. "JOL" -> JOL-20261215-0001
    name: Mapped[str] = mapped_column(String(120))
    price_kobo: Mapped[int] = mapped_column(BigInteger)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class InventoryItem(IdMixin, TimestampMixin, Base):
    """Raw ingredients and empty takeaway packs (category TAKEAWAY_PACK)."""

    __tablename__ = "inventory_items"
    __table_args__ = (CheckConstraint("quantity_on_hand >= 0", name="quantity_non_negative"),)

    name: Mapped[str] = mapped_column(String(120), unique=True)
    category: Mapped[InventoryCategory] = mapped_column(_enum(InventoryCategory, "inventory_category"), index=True)
    unit: Mapped[str] = mapped_column(String(16), default="unit")
    # Numeric(14, 3): fractional kg / litres as well as whole packs.
    quantity_on_hand: Mapped[Decimal] = mapped_column(Numeric(14, 3), default=Decimal("0"))
    reorder_level: Mapped[Decimal] = mapped_column(Numeric(14, 3), default=Decimal("0"))
    cost_per_unit_kobo: Mapped[int | None] = mapped_column(BigInteger)


# --------------------------------------------------------------------------- QR packs
class QRBatch(IdMixin, TimestampMixin, Base):
    __tablename__ = "qr_batches"
    __table_args__ = (CheckConstraint("quantity > 0", name="quantity_positive"),)

    menu_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("menu_items.id"), index=True)
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    serial_date: Mapped[date] = mapped_column(Date)
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price_kobo: Mapped[int] = mapped_column(BigInteger)  # price printed on the labels


class QRPack(IdMixin, TimestampMixin, Base):
    """One serialized, pre-packed portion. PRINTED -> RESERVED -> SOLD | SPOILED."""

    __tablename__ = "qr_packs"
    __table_args__ = (
        UniqueConstraint("menu_item_id", "serial_date", "sequence", name="uq_qr_packs_serial"),
        CheckConstraint("(status <> 'SOLD') OR (sold_at IS NOT NULL)", name="sold_has_timestamp"),
        Index("ix_qr_packs_status_menu_item", "status", "menu_item_id"),
    )

    code: Mapped[str] = mapped_column(String(32), unique=True)  # JOL-20261215-0001 (also the QR payload)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("qr_batches.id"), index=True)
    menu_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("menu_items.id"))
    serial_date: Mapped[date] = mapped_column(Date)
    sequence: Mapped[int] = mapped_column(Integer)
    price_kobo: Mapped[int] = mapped_column(BigInteger)  # snapshot at print time; orders use this price
    status: Mapped[QRPackStatus] = mapped_column(
        _enum(QRPackStatus, "qr_pack_status"), default=QRPackStatus.PRINTED, index=True
    )
    reserved_by_staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    spoiled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), index=True)


# --------------------------------------------------------------------------- customers
class Customer(IdMixin, TimestampMixin, Base):
    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint(r"phone_e164 ~ '^\+234[789][0-9]{9}$'", name="phone_e164_ng"),
        CheckConstraint("total_orders >= 0 AND total_spent_kobo >= 0", name="totals_non_negative"),
    )

    phone_e164: Mapped[str] = mapped_column(String(16), unique=True)
    name: Mapped[str | None] = mapped_column(String(120))
    total_orders: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_spent_kobo: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    last_order_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- orders
class Order(IdMixin, TimestampMixin, Base):
    """`created_at` is the moment of sale (client time for offline orders, clamped to now);
    `synced_at` is when the server first saw it."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("total_amount_kobo >= 0", name="total_non_negative"),
        # Every bank transfer needs the sender's name; the owner checks it against their bank alert.
        CheckConstraint(
            "payment_method <> 'BANK_TRANSFER' OR btrim(coalesce(offline_sender_name, '')) <> ''",
            name="transfer_sender_required",
        ),
        CheckConstraint(
            "payment_method <> 'PLATFORM' OR btrim(coalesce(external_order_ref, '')) <> ''",
            name="platform_ref_required",
        ),
        CheckConstraint(
            "payment_method <> 'POS_CARD' OR btrim(coalesce(payment_reference, '')) <> ''",
            name="card_ref_required",
        ),
        Index("ix_orders_match", "status", "payment_method", "total_amount_kobo", "created_at"),
        Index("ix_orders_shift_status", "shift_session_id", "status"),
    )

    client_event_id: Mapped[str] = mapped_column(String(64), unique=True)  # offline PWA idempotency key
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    shift_session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("shift_sessions.id"))
    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id"), index=True)

    payment_method: Mapped[PaymentMethod] = mapped_column(_enum(PaymentMethod, "payment_method"))
    status: Mapped[OrderStatus] = mapped_column(
        _enum(OrderStatus, "order_status"), default=OrderStatus.PENDING_PAYMENT, index=True
    )
    total_amount_kobo: Mapped[int] = mapped_column(BigInteger)
    is_offline: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    offline_sender_name: Mapped[str | None] = mapped_column(String(120))  # bank transfers: sender's account name
    offline_transfer_session_id: Mapped[str | None] = mapped_column(String(64))  # optional NIP session digits
    payment_reference: Mapped[str | None] = mapped_column(String(64))  # card: terminal approval code
    order_source: Mapped[str] = mapped_column(
        String(32), ForeignKey("order_sources.code"), default="WALK_IN", server_default="WALK_IN", index=True
    )
    external_order_ref: Mapped[str | None] = mapped_column(String(64))  # the delivery app's own order number
    customer_name: Mapped[str | None] = mapped_column(String(120))  # optional; blank = walk-in
    flagged_by_staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    flagged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrderItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("unit_price_kobo > 0", name="price_positive"),
        # A pack sits in at most one ACTIVE order line; a voided order releases its lines.
        Index("uq_order_items_active_pack", "qr_pack_id", unique=True, postgresql_where=text("released_at IS NULL")),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    menu_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("menu_items.id"))
    qr_pack_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("qr_packs.id"))
    unit_price_kobo: Mapped[int] = mapped_column(BigInteger)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # set when returned to shelf


# --------------------------------------------------------------------------- payments
class PaymentTransaction(IdMixin, Base):
    """A provider credit claimed by exactly one order (both columns are UNIQUE)."""

    __tablename__ = "payment_transactions"
    __table_args__ = (CheckConstraint("amount_kobo > 0", name="amount_positive"),)

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), unique=True)
    provider_transaction_reference: Mapped[str] = mapped_column(String(128), unique=True)
    virtual_account_number: Mapped[str | None] = mapped_column(String(32))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    sender_account_name: Mapped[str | None] = mapped_column(String(160))
    sender_bank_code: Mapped[str | None] = mapped_column(String(16))
    bank_session_id: Mapped[str | None] = mapped_column(String(64), index=True)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    verification_source: Mapped[VerificationSource] = mapped_column(
        _enum(VerificationSource, "verification_source")
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )


# --------------------------------------------------------------------------- expenses & audit
class Expense(IdMixin, TimestampMixin, Base):
    __tablename__ = "expenses"
    __table_args__ = (CheckConstraint("amount_kobo > 0", name="amount_positive"),)

    description: Mapped[str] = mapped_column(String(255))
    category: Mapped[str] = mapped_column(String(64), default="GENERAL", index=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    incurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    recorded_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    shift_session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("shift_sessions.id"), index=True)
    paid_from_till: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class AuditLog(IdMixin, Base):
    """Append-only. UPDATE/DELETE are blocked by an ORM guard AND a PostgreSQL trigger."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_entity", "entity_type", "entity_id"),
        Index("ix_audit_logs_action_created", "action", "created_at"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), index=True
    )
    action: Mapped[AuditAction] = mapped_column(_enum(AuditAction, "audit_action"))
    severity: Mapped[AuditSeverity] = mapped_column(_enum(AuditSeverity, "audit_severity"), index=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    approved_by_owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))  # 4-digit PIN override
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


@event.listens_for(AuditLog, "before_update")
@event.listens_for(AuditLog, "before_delete")
def _audit_log_is_immutable(*_: Any) -> None:
    raise RuntimeError("audit_logs is append-only")


# DB-level guard. NOTE: `alembic revision --autogenerate` does not emit triggers; copy these two
# statements into your initial migration (op.execute) or run them once by hand.
AUDIT_FN_DDL = DDL(
    "CREATE OR REPLACE FUNCTION audit_logs_block_mutation() RETURNS trigger AS $$ "
    "BEGIN RAISE EXCEPTION 'audit_logs is append-only'; END; $$ LANGUAGE plpgsql"
)
AUDIT_TRIGGER_DDL = DDL(
    "CREATE TRIGGER trg_audit_logs_append_only BEFORE UPDATE OR DELETE ON audit_logs "
    "FOR EACH ROW EXECUTE FUNCTION audit_logs_block_mutation()"
)
event.listen(AuditLog.__table__, "after_create", AUDIT_FN_DDL.execute_if(dialect="postgresql"))
event.listen(AuditLog.__table__, "after_create", AUDIT_TRIGGER_DDL.execute_if(dialect="postgresql"))


# --------------------------------------------------------------------------- row-lock helpers
T = TypeVar("T", bound=Base)


async def lock_row(db: AsyncSession, model: type[T], pk: uuid.UUID) -> T | None:
    """SELECT ... FOR UPDATE by primary key; refreshes an already-loaded instance."""
    stmt = (
        select(model)
        .where(getattr(model, "id") == pk)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def lock_pack_by_code(db: AsyncSession, code: str) -> QRPack | None:
    stmt = (
        select(QRPack)
        .where(QRPack.code == code)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()
