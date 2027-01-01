"""Pydantic v2 request / response schemas."""

import uuid
from datetime import datetime
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models import OrderStatus, PaymentMethod, QRPackStatus, UserRole


# ------------------------------------------------------------------ scan
class ScanPackRequest(BaseModel):
    code: str = Field(min_length=6, max_length=32)

    @field_validator("code", mode="before")
    @classmethod
    def _normalise(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v


class ScanPackResponse(BaseModel):
    code: str
    status: QRPackStatus
    menu_item_id: uuid.UUID
    menu_item_name: str
    price_kobo: int
    reserved_at: datetime | None


# ------------------------------------------------------------------ order sync
class OrderSyncItem(BaseModel):
    pack_code: str = Field(min_length=6, max_length=32)

    @field_validator("pack_code", mode="before")
    @classmethod
    def _normalise(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v


class OrderSyncIn(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    @field_validator("order_source", mode="before")
    @classmethod
    def _upper_source(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v

    client_event_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-:.]+$")
    payment_method: PaymentMethod
    total_amount_kobo: int = Field(gt=0)
    items: list[OrderSyncItem] = Field(min_length=1, max_length=50)
    created_at: AwareDatetime  # moment of sale on the device
    is_offline: bool = False
    customer_phone: str | None = Field(default=None, max_length=32)
    offline_sender_name: str | None = Field(default=None, max_length=120)
    offline_transfer_session_id: str | None = Field(default=None, max_length=64)
    payment_reference: str | None = Field(default=None, max_length=64)  # card terminal approval code
    order_source: str = Field(default="WALK_IN", pattern=r"^[A-Z0-9_]{2,32}$")
    external_order_ref: str | None = Field(default=None, max_length=64)  # delivery app's order number
    customer_name: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def _validate_order(self) -> Self:
        codes = [i.pack_code for i in self.items]
        if len(set(codes)) != len(codes):
            raise ValueError("duplicate pack_code in order")
        method = self.payment_method

        # Whether the source really is a delivery app is checked against the order_sources table at sync.
        if method is PaymentMethod.PLATFORM:
            if not self.external_order_ref:
                raise ValueError("delivery-app orders require external_order_ref (the app's order number)")
        else:
            self.external_order_ref = None

        if method is PaymentMethod.BANK_TRANSFER:
            if not self.offline_sender_name:
                raise ValueError("bank transfers require offline_sender_name (the sender's account name)")
        else:
            self.offline_sender_name = None
            self.offline_transfer_session_id = None

        if method is PaymentMethod.POS_CARD:
            if not self.payment_reference:
                raise ValueError("card payments require payment_reference (the POS terminal approval code)")
        elif method is not PaymentMethod.BANK_TRANSFER:
            self.payment_reference = None

        # Blank optional text is "not given".
        self.customer_name = self.customer_name or None
        self.customer_phone = self.customer_phone or None
        self.offline_transfer_session_id = self.offline_transfer_session_id or None
        return self


class OrderSyncBatchIn(BaseModel):
    # Raw dicts on purpose: one malformed order must not poison the whole offline queue.
    orders: list[dict[str, Any]] = Field(min_length=1, max_length=100)


class OrderSyncResult(BaseModel):
    client_event_id: str | None
    outcome: Literal["CREATED", "DUPLICATE", "REJECTED"]
    order_id: uuid.UUID | None = None
    status: OrderStatus | None = None
    reconcile_outcome: str | None = None
    error_code: str | None = None
    detail: str | None = None
    warnings: list[str] = Field(default_factory=list)


class OrderSyncBatchOut(BaseModel):
    results: list[OrderSyncResult]


# ------------------------------------------------------------------ shifts
class ShiftOpenIn(BaseModel):
    """Opening cash is NOT taken from the client any more: it is the owner's till float. Extra fields are ignored."""

    model_config = ConfigDict(extra="ignore")


class ShiftOpenOut(BaseModel):
    shift_id: uuid.UUID
    opened_at: datetime
    opening_cash_kobo: int


class OpeningFloatOut(BaseModel):
    opening_float_kobo: int


class ShopSettingsIn(BaseModel):
    opening_float_kobo: int = Field(ge=0, le=100_000_000)  # up to 1,000,000 naira
    owner_pin: str = Field(pattern=r"^\d{4}$")


class BlindCloseIn(BaseModel):
    physical_cash_kobo: int = Field(ge=0)
    physical_pack_count: int = Field(ge=0)
    notes: str | None = Field(default=None, max_length=1000)


class BlindCloseOut(BaseModel):
    shift_id: uuid.UUID
    closed_at: datetime
    expected_cash_kobo: int
    physical_cash_kobo: int
    cash_variance_kobo: int
    expected_pack_count: int
    physical_pack_count: int
    pack_variance: int
    unverified_offline_transfer_total_kobo: int
    pending_offline_transfer_total_kobo: int
    has_cash_variance: bool
    has_pack_variance: bool
    has_unverified_transfers: bool


# ------------------------------------------------------------------ QR batches
class QRBatchCreateIn(BaseModel):
    menu_item_id: uuid.UUID
    quantity: int = Field(gt=0)


# ------------------------------------------------------------------ auth
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pin: str = Field(pattern=r"^\d{4}$")
    device_label: str | None = Field(default=None, max_length=120)


class LoginOut(BaseModel):
    token: str | None = None  # only returned outside production; the PWA uses the HttpOnly cookie
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime
    user_id: uuid.UUID
    username: str
    full_name: str
    role: UserRole


class MeOut(BaseModel):
    user_id: uuid.UUID
    username: str
    full_name: str
    role: UserRole
    session_expires_at: datetime


# ------------------------------------------------------------------ owner-PIN actions
class OwnerPinIn(BaseModel):
    owner_pin: str = Field(pattern=r"^\d{4}$")


class VoidOrderIn(OwnerPinIn):
    reason: str = Field(min_length=3, max_length=255)
    # True: the pack is still sealed and in the shop, so it goes back on the shelf instead of being spoiled.
    return_to_shelf: bool = False


class SpoilPackIn(OwnerPinIn):
    reason: str = Field(min_length=3, max_length=255)


class ConfirmTransferIn(OwnerPinIn):
    note: str | None = Field(default=None, max_length=500)


class PendingPaymentOut(BaseModel):
    order_id: uuid.UUID
    status: OrderStatus
    payment_method: PaymentMethod
    order_source: str
    total_amount_kobo: int
    staff_id: uuid.UUID
    staff_name: str
    is_offline: bool
    customer_name: str | None
    offline_sender_name: str | None
    offline_transfer_session_id: str | None
    payment_reference: str | None
    external_order_ref: str | None
    created_at: datetime
    age_minutes: int
    pack_codes: list[str]


class PendingPaymentsOut(BaseModel):
    generated_at: datetime
    count: int
    total_kobo: int
    payments: list[PendingPaymentOut]


class RecentOrderOut(BaseModel):
    order_id: uuid.UUID
    created_at: datetime
    status: OrderStatus
    payment_method: PaymentMethod
    order_source: str
    total_amount_kobo: int
    staff_name: str
    customer_name: str | None
    customer_phone: str | None
    offline_sender_name: str | None
    payment_reference: str | None
    external_order_ref: str | None
    pack_codes: list[str]


class SummaryRow(BaseModel):
    payment_method: PaymentMethod
    order_source: str
    status: OrderStatus
    orders: int
    total_kobo: int


class SummaryOut(BaseModel):
    day: str
    completed_orders: int
    completed_total_kobo: int
    pending_orders: int
    pending_total_kobo: int
    voided_orders: int
    by_method: dict[str, int]  # completed sales, kobo
    by_source: dict[str, int]  # completed sales, kobo
    rows: list[SummaryRow]


class OverrideResult(BaseModel):
    ok: bool = True
    order_id: uuid.UUID | None = None
    pack_code: str | None = None
    status: str
    approved_by_owner_id: uuid.UUID


# ------------------------------------------------------------------ offline catalogue
class CatalogPack(BaseModel):
    code: str
    menu_item_id: uuid.UUID
    menu_item_name: str
    price_kobo: int


class CatalogOut(BaseModel):
    generated_at: datetime
    truncated: bool
    packs: list[CatalogPack]


# ------------------------------------------------------------------ order sources, menu, staff, current shift
class OrderSourceOut(BaseModel):
    code: str
    name: str
    is_platform: bool
    is_active: bool


class OrderSourceCreateIn(BaseModel):
    name: str = Field(min_length=2, max_length=40)


class OrderSourceActiveIn(BaseModel):
    active: bool


class ShiftCurrentOut(BaseModel):
    shift_id: uuid.UUID
    opened_at: datetime
    opening_cash_kobo: int


class MenuItemOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    price_kobo: int
    is_active: bool


class MenuItemCreateIn(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z]{2,8}$")
    name: str = Field(min_length=2, max_length=120)
    price_kobo: int = Field(gt=0)


class MenuItemUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    price_kobo: int | None = Field(default=None, gt=0)
    is_active: bool | None = None


class StaffOut(BaseModel):
    id: uuid.UUID
    username: str
    full_name: str
    role: UserRole
    is_active: bool
    locked: bool


class StaffCreateIn(OwnerPinIn):
    username: str = Field(pattern=r"^[a-z0-9._-]{3,32}$")
    full_name: str = Field(min_length=2, max_length=120)
    pin: str = Field(pattern=r"^\d{4}$")


class StaffResetPinIn(OwnerPinIn):
    new_pin: str = Field(pattern=r"^\d{4}$")


class StaffActiveIn(OwnerPinIn):
    active: bool


# ------------------------------------------------------------------ owner credential reset (via Telegram)
class CredentialResetIn(BaseModel):
    change: Literal["PIN", "USERNAME"]
    owner_pin: str = Field(pattern=r"^\d{4}$")


class CredentialResetOut(BaseModel):
    code: str
    expires_in_seconds: int
