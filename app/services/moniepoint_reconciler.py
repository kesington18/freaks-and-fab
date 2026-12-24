"""Moniepoint / Monnify Transaction Query client + offline-transfer reconciliation.

Flow for an offline BANK_TRANSFER order (status PENDING_SYNC_VERIFICATION):
  1. query settled credits on the shop's static Reserved Virtual Account within
     +/- `reconcile_window_minutes` of `order.created_at`;
  2. keep credits whose amount equals the order total in kobo and whose
     `transactionReference` is not already stored in `payment_transactions` (1-to-1 claim);
  3. match `paymentSourceInformation.accountName` (>= 50 % token overlap) OR the
     `paymentSourceInformation.sessionId` suffix against what the cashier typed;
  4. matched   -> PaymentTransaction(RECONCILED_POLL), order COMPLETED, packs SOLD;
     unmatched after the NIP grace window -> order UNVERIFIED_DISCREPANCY, shift counter + AuditLog.

No row locks are held while talking to the provider; claims re-lock the order afterwards and rely
on the UNIQUE constraints (provider reference, order_id) as the final arbiter against races with
the webhook.
"""

import asyncio
import logging
import re
import time
import uuid
from urllib.parse import quote
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.models import (
    AuditAction,
    AuditSeverity,
    Order,
    OrderStatus,
    PaymentMethod,
    PaymentTransaction,
    VerificationSource,
    lock_row,
    utcnow,
)
from app.services.audit import write_audit
from app.services.events import publish
from app.services.notifier import notify_owner
from app.services.qr_generator import format_naira
from app.services.orders import CLAIMABLE_STATUSES, adjust_shift_unverified_total, complete_order

logger = logging.getLogger(__name__)

SETTLED_STATUSES = frozenset({"PAID", "SUCCESS", "SUCCESSFUL"})
_ADVISORY_LOCK_KEY = 7_340_211  # single poller across workers


class ReconcilerUnavailable(RuntimeError):
    """Provider could not be queried; never treated as evidence that a payment is missing."""


class ReconcileOutcome(StrEnum):
    RECONCILED = "RECONCILED"
    PENDING = "PENDING"
    FLAGGED_DISCREPANCY = "FLAGGED_DISCREPANCY"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    SKIPPED = "SKIPPED"


class WebhookStatus(StrEnum):
    COMPLETED = "COMPLETED"
    DUPLICATE = "DUPLICATE"
    UNMATCHED = "UNMATCHED"


@dataclass(frozen=True, slots=True)
class WebhookOutcome:
    status: WebhookStatus
    order_id: uuid.UUID | None = None


# --------------------------------------------------------------------------- parsing
@dataclass(frozen=True, slots=True)
class ProviderTransaction:
    reference: str
    amount_kobo: int
    paid_at: datetime  # UTC
    status: str
    currency: str
    destination_account: str | None
    sender_name: str | None
    sender_bank_code: str | None
    session_id: str | None
    raw: Mapping[str, Any]
    product_type: str | None = None  # e.g. RESERVED_ACCOUNT
    product_reference: str | None = None  # the reserved account's accountReference


def naira_to_kobo(value: Any) -> int:
    """Exact NGN -> kobo conversion; rejects fractional kobo, non-finite and non-positive values."""
    if value is None or isinstance(value, bool):
        raise ValueError("missing amount")
    try:
        kobo = Decimal(str(value)) * 100
    except InvalidOperation as exc:
        raise ValueError(f"invalid amount: {value!r}") from exc
    if not kobo.is_finite() or kobo != kobo.to_integral_value():
        raise ValueError(f"amount has fractional kobo or is not finite: {value!r}")
    if kobo <= 0:
        raise ValueError("amount must be positive")
    return int(kobo)


_DATETIME_FORMATS = ("%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")


def parse_provider_datetime(value: Any, tz_name: str) -> datetime:
    """Parse the provider's timestamp variants into aware UTC. Naive values are in `tz_name`."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing timestamp")
    text = value.strip()
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _DATETIME_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(f"unrecognised timestamp: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
    return parsed.astimezone(timezone.utc)


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_provider_transaction(data: Mapping[str, Any]) -> ProviderTransaction:
    """Normalise a Monnify/Moniepoint transaction (webhook `eventData` or query-API item)."""
    settings = get_settings()
    reference = _clean(data.get("transactionReference"))
    if reference is None:
        raise ValueError("missing transactionReference")

    # The sender block has different names per API: webhooks use `paymentSourceInformation` (with a
    # NIP `sessionId`); the transaction-status / list APIs use `accountPayments` / `accountDetails`
    # (sender name, masked account number, bank code, but no session id).
    sources = data.get("paymentSourceInformation")
    if isinstance(sources, Mapping):
        sources = [sources]
    first: Mapping[str, Any] = next((s for s in (sources or []) if isinstance(s, Mapping)), {})
    if not first:
        payments = data.get("accountPayments")
        first = next((p for p in (payments or []) if isinstance(p, Mapping)), {})
    if not first and isinstance(data.get("accountDetails"), Mapping):
        first = data["accountDetails"]
    product = data.get("product")

    amount_raw = data.get("amountPaid", first.get("amountPaid"))
    paid_raw = data.get("paidOn") or data.get("completedOn") or data.get("createdOn")

    dest = data.get("destinationAccountInformation")
    destination = _clean(dest.get("accountNumber")) if isinstance(dest, Mapping) else _clean(data.get("accountNumber"))

    return ProviderTransaction(
        reference=reference,
        amount_kobo=naira_to_kobo(amount_raw),
        paid_at=parse_provider_datetime(paid_raw, settings.provider_timezone),
        status=(_clean(data.get("paymentStatus")) or "").upper(),
        currency=(_clean(data.get("currencyCode")) or _clean(data.get("currency")) or "NGN").upper(),
        destination_account=destination,
        sender_name=_clean(first.get("accountName")),
        sender_bank_code=_clean(first.get("bankCode")),
        session_id=_clean(first.get("sessionId")),
        raw=dict(data),
        product_type=_clean(product.get("type")) if isinstance(product, Mapping) else None,
        product_reference=_clean(product.get("reference")) if isinstance(product, Mapping) else None,
    )


def belongs_to_shop_account(
    txn: ProviderTransaction, *, account_number: str | None, account_reference: str | None
) -> bool:
    """False for credits that demonstrably belong to something else (cards, other reserved accounts).
    Fields a payload does not carry are not held against it."""
    if txn.product_type and txn.product_type.upper() != "RESERVED_ACCOUNT":
        return False
    if account_reference and txn.product_reference and txn.product_reference != account_reference:
        return False
    if account_number and txn.destination_account and txn.destination_account != account_number:
        return False
    return True


# --------------------------------------------------------------------------- matching (pure)
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(name: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(name.lower()) if len(t) > 1}


def name_overlap_score(typed_name: str, account_name: str) -> float:
    """Share of the cashier-typed name tokens found in the sender's account name (0..1)."""
    typed, account = _tokens(typed_name), _tokens(account_name)
    if not typed or not account:
        return 0.0
    return len(typed & account) / len(typed)


def session_suffix_matches(provider_session_id: str | None, typed_session_id: str | None, min_len: int) -> bool:
    """The cashier types the tail of the NIP session id shown on the customer's receipt."""
    if not provider_session_id or not typed_session_id:
        return False
    provider = re.sub(r"\D", "", provider_session_id)
    typed = re.sub(r"\D", "", typed_session_id)
    return len(typed) >= min_len and provider.endswith(typed)


@dataclass(frozen=True, slots=True)
class OfflineMatch:
    session_matched: bool
    name_score: float


def score_offline_match(
    *,
    sender_name: str | None,
    session_id: str | None,
    txn: ProviderTransaction,
    name_threshold: float,
    min_suffix_len: int,
) -> OfflineMatch | None:
    """None when neither the session suffix nor the name satisfies the matching rules."""
    session_ok = session_suffix_matches(txn.session_id, session_id, min_suffix_len)
    score = name_overlap_score(sender_name, txn.sender_name) if sender_name and txn.sender_name else 0.0
    if session_ok or score >= name_threshold:
        return OfflineMatch(session_matched=session_ok, name_score=score)
    return None


def rank_offline_candidates(
    *,
    created_at: datetime,
    amount_kobo: int,
    sender_name: str | None,
    session_id: str | None,
    candidates: Sequence[ProviderTransaction],
    claimed_references: set[str],
    settings: Settings,
    account_number: str | None = None,
    account_reference: str | None = None,
) -> list[tuple[ProviderTransaction, OfflineMatch]]:
    """Filter + rank provider credits for one offline order (best first)."""
    window = timedelta(minutes=settings.reconcile_window_minutes)
    ranked: list[tuple[ProviderTransaction, OfflineMatch]] = []
    for txn in candidates:
        if txn.reference in claimed_references:
            continue
        if txn.status not in SETTLED_STATUSES or txn.currency != "NGN" or txn.amount_kobo != amount_kobo:
            continue
        if not belongs_to_shop_account(txn, account_number=account_number, account_reference=account_reference):
            continue
        if abs(txn.paid_at - created_at) > window:
            continue
        match = score_offline_match(
            sender_name=sender_name,
            session_id=session_id,
            txn=txn,
            name_threshold=settings.name_match_threshold,
            min_suffix_len=settings.session_id_min_suffix_len,
        )
        if match is not None:
            ranked.append((txn, match))
    ranked.sort(key=lambda pair: (not pair[1].session_matched, -pair[1].name_score, abs(pair[0].paid_at - created_at)))
    return ranked


# --------------------------------------------------------------------------- provider client
class MoniepointClient:
    def __init__(self, settings: Settings | None = None, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings or get_settings()
        self._http = http or httpx.AsyncClient(
            base_url=self._settings.moniepoint_base_url,
            timeout=httpx.Timeout(15.0, connect=5.0),
        )
        self._token: str | None = None
        self._token_expiry = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _ensure_token(self, *, force: bool = False) -> str:
        s = self._settings
        api_key, secret = s.moniepoint_api_key.get_secret_value(), s.moniepoint_secret_key.get_secret_value()
        if not api_key or not secret:
            raise ReconcilerUnavailable("Moniepoint credentials are not configured")
        async with self._token_lock:
            if not force and self._token and time.monotonic() < self._token_expiry - 30:
                return self._token
            try:
                resp = await self._http.post(s.moniepoint_auth_path, auth=httpx.BasicAuth(api_key, secret))
                resp.raise_for_status()
                body = resp.json().get("responseBody") or {}
                token = body["accessToken"]
                expires_in = int(body.get("expiresIn", 300))
            except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
                raise ReconcilerUnavailable(f"auth failed: {exc!r}") from exc
            self._token = str(token)
            self._token_expiry = time.monotonic() + expires_in
            return self._token

    async def _get_json(
        self, path: str, params: Mapping[str, Any] | None = None, *, allow_404: bool = False
    ) -> Mapping[str, Any]:
        for attempt in (1, 2):
            token = await self._ensure_token(force=attempt == 2)
            try:
                resp = await self._http.get(
                    path,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as exc:
                raise ReconcilerUnavailable(f"query failed: {exc!r}") from exc
            if resp.status_code == 401 and attempt == 1:
                continue
            if resp.status_code == 404 and allow_404:
                return {}
            if resp.status_code >= 400:
                raise ReconcilerUnavailable(f"query returned HTTP {resp.status_code}")
            try:
                body = resp.json()
            except ValueError as exc:
                raise ReconcilerUnavailable("query returned non-JSON") from exc
            if not isinstance(body, Mapping) or body.get("requestSuccessful") is False:
                raise ReconcilerUnavailable("query reported failure")
            return body
        raise ReconcilerUnavailable("query unauthorised")

    @staticmethod
    def _extract_items(body: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], int | None]:
        rb = body.get("responseBody")
        if isinstance(rb, list):
            return [i for i in rb if isinstance(i, Mapping)], None
        if isinstance(rb, Mapping):
            for key in ("content", "transactions", "items"):
                if isinstance(rb.get(key), list):
                    total = rb.get("totalPages")
                    return [i for i in rb[key] if isinstance(i, Mapping)], int(total) if total is not None else None
            if "transactionReference" in rb:
                return [rb], None
        return [], None

    async def get_transaction(self, reference: str) -> ProviderTransaction | None:
        """Authoritative status of one transaction (Monnify "Get Transaction Status"). None when the
        provider does not know the reference or it has no settled payment details yet."""
        path = self._settings.moniepoint_transaction_path.format(reference=quote(reference, safe=""))
        body = await self._get_json(path, allow_404=True)
        rb = body.get("responseBody")
        if not isinstance(rb, Mapping) or not rb:
            return None
        try:
            return parse_provider_transaction(rb)
        except (ValueError, TypeError):
            return None

    async def query_credits(self, *, start: datetime, end: datetime) -> list[ProviderTransaction]:
        """Settled collection transactions between `start` and `end` (paged; `from`/`to` are Unix ms).
        The window, amount, status and account are all re-checked locally by the caller, so provider-side
        filtering quirks cannot widen a match."""
        s = self._settings
        results: list[ProviderTransaction] = []
        for page in range(s.moniepoint_query_max_pages):
            params = {
                "from": int(start.timestamp() * 1000),
                "to": int(end.timestamp() * 1000),
                "paymentStatus": "PAID",
                "page": page,
                "size": s.moniepoint_query_page_size,
            }
            items, total_pages = self._extract_items(await self._get_json(s.moniepoint_query_path, params))
            for raw in items:
                if str(raw.get("paymentStatus", "")).upper() not in SETTLED_STATUSES:
                    continue
                try:
                    results.append(parse_provider_transaction(raw))
                except (ValueError, TypeError) as exc:
                    logger.warning("skipping unparseable provider transaction: %s", exc)
            if total_pages is not None:
                if page + 1 >= total_pages:
                    break
            elif len(items) < s.moniepoint_query_page_size:
                break
        return results


_client: MoniepointClient | None = None


def get_moniepoint_client() -> MoniepointClient:
    global _client
    if _client is None:
        _client = MoniepointClient()
    return _client


async def close_moniepoint_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


# --------------------------------------------------------------------------- claiming
async def _claim_with_payment(
    db: AsyncSession,
    order_id: uuid.UUID,
    txn: ProviderTransaction,
    source: VerificationSource,
    *,
    now: datetime,
) -> bool:
    """Atomically bind `txn` to the order and complete it. Commits. False if the claim lost."""
    settings = get_settings()
    claimed = False
    try:
        async with db.begin_nested():
            order = await lock_row(db, Order, order_id)
            if (
                order is not None
                and order.status in CLAIMABLE_STATUSES
                and order.total_amount_kobo == txn.amount_kobo
            ):
                db.add(
                    PaymentTransaction(
                        id=uuid.uuid4(),
                        order_id=order.id,
                        provider_transaction_reference=txn.reference,
                        virtual_account_number=txn.destination_account or settings.moniepoint_virtual_account_number or None,
                        amount_kobo=txn.amount_kobo,
                        sender_account_name=txn.sender_name,
                        sender_bank_code=txn.sender_bank_code,
                        bank_session_id=txn.session_id,
                        raw_payload=dict(txn.raw),
                        verification_source=source,
                        paid_at=txn.paid_at,
                    )
                )
                await db.flush()  # UNIQUE(reference) / UNIQUE(order_id) enforce the 1-to-1 claim
                was_offline = order.status is not OrderStatus.PENDING_PAYMENT
                await complete_order(db, order, now=now)
                if was_offline:
                    await write_audit(
                        db,
                        action=AuditAction.OFFLINE_TRANSFER_RECONCILED,
                        severity=AuditSeverity.INFO,
                        entity_type="Order",
                        entity_id=order.id,
                        details={
                            "provider_reference": txn.reference,
                            "source": source.value,
                            "amount_kobo": txn.amount_kobo,
                            "sender_name": txn.sender_name,
                        },
                    )
                claimed = True
    except IntegrityError:
        claimed = False
    await db.commit()  # always: releases the row locks, persists on success
    if claimed:
        publish("order_updated", {"order_id": str(order_id), "status": "COMPLETED", "via": source.value})
    return claimed


async def _bump_retry(db: AsyncSession, order_id: uuid.UUID, now: datetime) -> None:
    await db.execute(
        update(Order)
        .where(Order.id == order_id)
        .values(sync_retry_count=Order.sync_retry_count + 1, last_reconciled_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def _flag_discrepancy(db: AsyncSession, order_id: uuid.UUID, now: datetime, window_minutes: int) -> bool:
    flagged = False
    alert = ""
    async with db.begin_nested():
        order = await lock_row(db, Order, order_id)
        if order is not None and order.status is OrderStatus.PENDING_SYNC_VERIFICATION:
            order.status = OrderStatus.UNVERIFIED_DISCREPANCY
            order.flagged_by_staff_id = order.staff_id
            order.flagged_at = now
            order.last_reconciled_at = now
            order.sync_retry_count += 1
            if order.shift_session_id is not None:
                await adjust_shift_unverified_total(db, order.shift_session_id, order.total_amount_kobo)
            await write_audit(
                db,
                action=AuditAction.OFFLINE_TRANSFER_UNVERIFIED,
                severity=AuditSeverity.HIGH,
                actor_user_id=order.staff_id,
                entity_type="Order",
                entity_id=order.id,
                details={
                    "amount_kobo": order.total_amount_kobo,
                    "offline_sender_name": order.offline_sender_name,
                    "offline_transfer_session_id": order.offline_transfer_session_id,
                    "order_created_at": order.created_at.isoformat(),
                    "window_minutes": window_minutes,
                    "reason": "no matching settled credit on the reserved virtual account",
                },
            )
            flagged = True
            alert = (
                f"🚨 Unverified transfer ₦{format_naira(order.total_amount_kobo)} "
                f"from {order.offline_sender_name or 'unknown'} — no matching credit found"
            )
    await db.commit()
    if flagged:
        publish("order_updated", {"order_id": str(order_id), "status": "UNVERIFIED_DISCREPANCY"})
        notify_owner(alert)
    return flagged


# --------------------------------------------------------------------------- public API
async def reconcile_offline_order(
    db: AsyncSession,
    order: Order,
    *,
    client: MoniepointClient | None = None,
    now: datetime | None = None,
) -> ReconcileOutcome:
    """Try to settle one PENDING_SYNC_VERIFICATION order. Commits as it goes."""
    settings = get_settings()
    now = now or utcnow()
    if order.status is not OrderStatus.PENDING_SYNC_VERIFICATION:
        return ReconcileOutcome.SKIPPED

    order_id, created_at, amount = order.id, order.created_at, order.total_amount_kobo
    sender_name, session_id = order.offline_sender_name, order.offline_transfer_session_id
    account = settings.moniepoint_virtual_account_number
    window = timedelta(minutes=settings.reconcile_window_minutes)
    client = client or get_moniepoint_client()

    try:
        candidates = await client.query_credits(start=created_at - window, end=created_at + window)
    except ReconcilerUnavailable as exc:
        logger.warning("reconcile %s: provider unavailable: %s", order_id, exc)
        await _bump_retry(db, order_id, now)
        return ReconcileOutcome.PROVIDER_UNAVAILABLE

    claimed_refs: set[str] = set()
    if candidates:
        claimed_refs = set(
            (
                await db.execute(
                    select(PaymentTransaction.provider_transaction_reference).where(
                        PaymentTransaction.provider_transaction_reference.in_([c.reference for c in candidates])
                    )
                )
            ).scalars()
        )

    ranked = rank_offline_candidates(
        created_at=created_at,
        amount_kobo=amount,
        sender_name=sender_name,
        session_id=session_id,
        candidates=candidates,
        claimed_references=claimed_refs,
        settings=settings,
        account_number=account or None,
        account_reference=settings.moniepoint_account_reference or None,
    )
    for txn, _match in ranked:
        if await _claim_with_payment(db, order_id, txn, VerificationSource.RECONCILED_POLL, now=now):
            return ReconcileOutcome.RECONCILED

    if now >= created_at + timedelta(minutes=settings.nip_grace_minutes):
        if await _flag_discrepancy(db, order_id, now, settings.reconcile_window_minutes):
            return ReconcileOutcome.FLAGGED_DISCREPANCY
        return ReconcileOutcome.SKIPPED

    await _bump_retry(db, order_id, now)
    return ReconcileOutcome.PENDING


async def process_webhook_transaction(db: AsyncSession, txn: ProviderTransaction) -> WebhookOutcome:
    """Bind a verified, successful webhook credit to the matching pending order (exact kobo)."""
    settings = get_settings()
    now = utcnow()

    existing = (
        await db.execute(
            select(PaymentTransaction.order_id).where(
                PaymentTransaction.provider_transaction_reference == txn.reference
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return WebhookOutcome(WebhookStatus.DUPLICATE, existing)

    window = timedelta(minutes=settings.reconcile_window_minutes)
    lookback = timedelta(minutes=settings.webhook_online_lookback_minutes)
    orders = (
        (
            await db.execute(
                select(Order)
                .where(
                    Order.status.in_(CLAIMABLE_STATUSES),
                    Order.payment_method == PaymentMethod.BANK_TRANSFER,
                    Order.total_amount_kobo == txn.amount_kobo,
                    Order.created_at >= txn.paid_at - lookback,
                    Order.created_at <= txn.paid_at + window,
                )
                .order_by(Order.created_at.asc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )

    ranked: list[tuple[tuple[int, float, float], uuid.UUID]] = []
    for order in orders:
        if order.is_offline:
            if abs(txn.paid_at - order.created_at) > window:
                continue
            match = score_offline_match(
                sender_name=order.offline_sender_name,
                session_id=order.offline_transfer_session_id,
                txn=txn,
                name_threshold=settings.name_match_threshold,
                min_suffix_len=settings.session_id_min_suffix_len,
            )
            if match is None:
                continue  # offline orders must prove identity; amount alone is not enough
            key = (0, -(2.0 if match.session_matched else match.name_score), order.created_at.timestamp())
        else:
            key = (1, 0.0, order.created_at.timestamp())  # online: oldest first
        ranked.append((key, order.id))
    ranked.sort(key=lambda item: item[0])

    for _key, order_id in ranked:
        if await _claim_with_payment(db, order_id, txn, VerificationSource.WEBHOOK, now=now):
            return WebhookOutcome(WebhookStatus.COMPLETED, order_id)

    # Another path may have stored this exact reference while we were matching.
    raced = (
        await db.execute(
            select(PaymentTransaction.order_id).where(
                PaymentTransaction.provider_transaction_reference == txn.reference
            )
        )
    ).scalar_one_or_none()
    if raced is not None:
        return WebhookOutcome(WebhookStatus.DUPLICATE, raced)

    await write_audit(
        db,
        action=AuditAction.WEBHOOK_UNMATCHED,
        severity=AuditSeverity.WARNING,
        entity_type="PaymentReference",
        entity_id=txn.reference,
        details={
            "amount_kobo": txn.amount_kobo,
            "sender_name": txn.sender_name,
            "bank_session_id": txn.session_id,
            "paid_at": txn.paid_at.isoformat(),
            "note": "no pending order matched; the poller can still claim it for a late-syncing offline order",
        },
    )
    await db.commit()
    return WebhookOutcome(WebhookStatus.UNMATCHED)


async def reconcile_pending_orders(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    client: MoniepointClient | None = None,
    now: datetime | None = None,
) -> int:
    """Poll pass over PENDING_SYNC_VERIFICATION orders. A Postgres advisory lock keeps multiple
    API workers from polling concurrently. Returns the number of orders examined."""
    settings = get_settings()
    now = now or utcnow()
    async with session_factory() as lock_db:
        got_lock = (await lock_db.execute(select(func.pg_try_advisory_xact_lock(_ADVISORY_LOCK_KEY)))).scalar_one()
        if not got_lock:
            return 0
        async with session_factory() as db:
            cutoff = now - timedelta(seconds=settings.reconcile_min_retry_gap_seconds)
            ids = (
                (
                    await db.execute(
                        select(Order.id)
                        .where(
                            Order.status == OrderStatus.PENDING_SYNC_VERIFICATION,
                            (Order.last_reconciled_at.is_(None)) | (Order.last_reconciled_at < cutoff),
                        )
                        .order_by(Order.created_at.asc())
                        .limit(settings.reconcile_poll_batch_size)
                    )
                )
                .scalars()
                .all()
            )
            await db.commit()
            for order_id in ids:
                order = await db.get(Order, order_id, populate_existing=True)
                if order is None:
                    continue
                try:
                    await reconcile_offline_order(db, order, client=client, now=now)
                except Exception:  # noqa: BLE001 - one bad order must not stop the pass
                    logger.exception("reconcile failed for order %s", order_id)
                    await db.rollback()
            return len(ids)
