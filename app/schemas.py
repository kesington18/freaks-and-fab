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

    client_event_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-:.]+$")
    payment_method: PaymentMethod
    total_amount_kobo: int = Field(gt=0)
    items: list[OrderSyncItem] = Field(min_length=1, max_length=50)
    created_at: AwareDatetime  # moment of sale on the device
    is_offline: bool = False
    customer_phone: str | None = Field(default=None, max_length=32)
    offline_sender_name: str | None = Field(default=None, max_length=120)
    offline_transfer_session_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _validate_order(self) -> Self:
        codes = [i.pack_code for i in self.items]
        if len(set(codes)) != len(codes):
            raise ValueError("duplicate pack_code in order")
        if self.payment_method is PaymentMethod.BANK_TRANSFER and self.is_offline:
            if not self.offline_sender_name or not self.offline_transfer_session_id:
                raise ValueError(
                    "offline BANK_TRANSFER orders require non-empty offline_sender_name "
                    "and offline_transfer_session_id"
                )
        else:
            self.offline_sender_name = None
            self.offline_transfer_session_id = None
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
    opening_cash_kobo: int = Field(ge=0)


class ShiftOpenOut(BaseModel):
    shift_id: uuid.UUID
    opened_at: datetime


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
    token: str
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


class SpoilPackIn(OwnerPinIn):
    reason: str = Field(min_length=3, max_length=255)


class ConfirmTransferIn(OwnerPinIn):
    note: str | None = Field(default=None, max_length=500)


class PendingTransferOut(BaseModel):
    order_id: uuid.UUID
    status: OrderStatus
    total_amount_kobo: int
    staff_id: uuid.UUID
    staff_name: str
    is_offline: bool
    offline_sender_name: str | None
    offline_transfer_session_id: str | None
    created_at: datetime
    age_minutes: int
    pack_codes: list[str]


class PendingTransfersOut(BaseModel):
    generated_at: datetime
    count: int
    total_kobo: int
    transfers: list[PendingTransferOut]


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
