"""Database-free tests for the pure logic in Slice 1 (run: pytest -q)."""

import re
from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.config import get_settings
from app.models import Base
from app.security import (
    DUMMY_PIN_HASH,
    compute_hmac_sha512,
    generate_session_token,
    hash_pin,
    hash_token,
    normalize_ng_phone,
    verify_hmac_sha512,
    verify_pin,
)
from app.services.moniepoint_reconciler import (
    belongs_to_shop_account,
    naira_to_kobo,
    name_overlap_score,
    parse_provider_datetime,
    parse_provider_transaction,
    rank_offline_candidates,
    session_suffix_matches,
)
from pydantic import ValidationError

from app.schemas import OrderSyncIn
from scripts.inspect_transaction import REDACTED, redact_sensitive
from app.services.sources import slugify_code
from app.services.qr_generator import LabelSpec, format_naira, make_serial, render_labels_pdf


def test_pin_hash_roundtrip() -> None:
    h = hash_pin("1234")
    assert verify_pin("1234", h) and not verify_pin("1235", h) and not verify_pin("12345", h)
    with pytest.raises(ValueError):
        hash_pin("12a4")


def test_hmac_sha512() -> None:
    body = b'{"eventType":"SUCCESSFUL_TRANSACTION"}'
    sig = compute_hmac_sha512(body, "secret")
    assert verify_hmac_sha512(body, sig, "secret")
    assert verify_hmac_sha512(body, sig.upper(), "secret")
    assert not verify_hmac_sha512(body + b" ", sig, "secret")
    assert not verify_hmac_sha512(body, sig, "other")
    assert not verify_hmac_sha512(body, "", "secret") and not verify_hmac_sha512(body, sig, "")


@pytest.mark.parametrize(
    "raw", ["08012345678", "8012345678", "2348012345678", "+2348012345678", "0801 234 5678", "+234-801-234-5678"]
)
def test_phone_ok(raw: str) -> None:
    assert normalize_ng_phone(raw) == "+2348012345678"


@pytest.mark.parametrize("raw", ["", "0601234567", "12345", "+14155550123", "0801234567a", "080123456789"])
def test_phone_bad(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_ng_phone(raw)


def test_amounts() -> None:
    assert naira_to_kobo(1500) == 150000 and naira_to_kobo("1500.50") == 150050 and naira_to_kobo(1500.0) == 150000
    for bad in (0, -1, "abc", None, "10.005", float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            naira_to_kobo(bad)


def test_datetime_parsing() -> None:
    lagos = parse_provider_datetime("2026-12-15 10:23:45.0", "Africa/Lagos")
    assert lagos == datetime(2026, 12, 15, 9, 23, 45, tzinfo=timezone.utc)
    assert parse_provider_datetime("15/12/2026 04:51:18 PM", "Africa/Lagos").hour == 15
    assert parse_provider_datetime("2026-12-15T09:23:45Z", "Africa/Lagos").hour == 9
    assert parse_provider_datetime(1765790625000, "Africa/Lagos").tzinfo is not None
    with pytest.raises(ValueError):
        parse_provider_datetime("yesterday", "Africa/Lagos")


def test_name_and_session_matching() -> None:
    assert name_overlap_score("Ade Bello", "BELLO ADEBAYO ADE") == 1.0
    assert name_overlap_score("Ade Bello", "JOHN ADE") == 0.5
    assert name_overlap_score("Chinedu Okeke", "JOHN ADE") == 0.0
    assert name_overlap_score("", "JOHN ADE") == 0.0
    sid = "090405261215102345123456789012"
    assert session_suffix_matches(sid, "789012", 6) and session_suffix_matches(sid, "56789012", 6)
    assert not session_suffix_matches(sid, "789013", 6) and not session_suffix_matches(sid, "9012", 6)
    assert not session_suffix_matches(None, "789012", 6)


def _txn(ref: str, amount: float, paid_on: str, name: str, session: str, status: str = "PAID") -> dict:
    return {
        "transactionReference": ref,
        "amountPaid": amount,
        "paidOn": paid_on,
        "paymentStatus": status,
        "currency": "NGN",
        "destinationAccountInformation": {"accountNumber": "5500000001"},
        "paymentSourceInformation": [{"accountName": name, "bankCode": "058", "sessionId": session, "amountPaid": amount}],
    }


def test_ranking_rules() -> None:
    s = get_settings()
    created = datetime(2026, 12, 15, 9, 20, tzinfo=timezone.utc)  # 10:20 Lagos
    cands = [
        parse_provider_transaction(_txn("A", 1500, "2026-12-15 10:22:00.0", "ADE BELLO", "111111222222")),
        parse_provider_transaction(_txn("B", 1500, "2026-12-15 10:21:00.0", "JANE DOE", "999999888888")),
        parse_provider_transaction(_txn("C", 1500, "2026-12-15 11:30:00.0", "ADE BELLO", "111111222222")),  # outside window
        parse_provider_transaction(_txn("D", 2000, "2026-12-15 10:22:00.0", "ADE BELLO", "111111222222")),  # wrong amount
        parse_provider_transaction(_txn("E", 1500, "2026-12-15 10:22:00.0", "ADE BELLO", "111111222222", "PENDING")),
    ]
    kw = dict(created_at=created, amount_kobo=150000, candidates=cands, settings=s, account_number="5500000001")
    ranked = rank_offline_candidates(sender_name="Ade Bello", session_id=None, claimed_references=set(), **kw)
    assert [t.reference for t, _ in ranked] == ["A"]
    # session-suffix alone is enough, and beats a name-only match
    ranked = rank_offline_candidates(sender_name="Jane Doe", session_id="222222", claimed_references=set(), **kw)
    assert [t.reference for t, _ in ranked] == ["A", "B"]
    # 1-to-1 claim lock
    ranked = rank_offline_candidates(sender_name="Ade Bello", session_id=None, claimed_references={"A"}, **kw)
    assert ranked == []


def test_serial_and_money_format() -> None:
    from datetime import date

    assert make_serial("JOL", date(2026, 12, 15), 1) == "JOL-20261215-0001"
    assert format_naira(150000) == "1,500" and format_naira(150050) == "1,500.50"


def test_label_pdf_has_one_40x30_page_per_label() -> None:
    labels = [LabelSpec(f"JOL-20261215-{i:04d}", "Jollof Rice & Chicken Special Pack", 1_250_000) for i in range(1, 6)]
    pdf = render_labels_pdf(labels)
    assert pdf.startswith(b"%PDF")
    assert len(re.findall(rb"/Type /Page[^s]", pdf)) == 5
    boxes = set(re.findall(rb"/MediaBox \[ 0 0 ([\d.]+) ([\d.]+) \]", pdf))
    assert boxes == {(b"113.3858", b"85.03937")}  # 40 mm x 30 mm in points
    with pytest.raises(ValueError):
        render_labels_pdf([])


def test_schema_compiles_for_postgres() -> None:
    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        sql = str(CreateTable(table).compile(dialect=dialect))
        assert table.name in sql
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=dialect))
    names = {t.name for t in Base.metadata.sorted_tables}
    assert names == {
        "users", "shift_sessions", "menu_items", "inventory_items", "qr_batches", "qr_packs", "customers",
        "orders", "order_items", "payment_transactions", "expenses", "audit_logs", "auth_sessions", "order_sources",
        "shop_settings",
    }


def test_status_api_shape_falls_back_to_account_payments() -> None:
    """Transaction-status / list APIs have no paymentSourceInformation: use accountPayments."""
    data = {
        "transactionReference": "MNFY|1|2|3",
        "amountPaid": "100.00",
        "paidOn": "26/02/2020 09:38:13 AM",
        "paymentStatus": "PAID",
        "currency": "NGN",
        "product": {"type": "RESERVED_ACCOUNT", "reference": "shop-001"},
        "accountDetails": {"accountName": "X", "accountNumber": "******7503", "bankCode": "000001"},
        "accountPayments": [{"accountName": "DAMILARE SAMUEL", "accountNumber": "******7503", "bankCode": "000001"}],
    }
    t = parse_provider_transaction(data)
    assert t.sender_name == "DAMILARE SAMUEL" and t.session_id is None
    assert (t.product_type, t.product_reference, t.amount_kobo) == ("RESERVED_ACCOUNT", "shop-001", 10000)


def test_shop_account_filter() -> None:
    base = _txn("R", 1500, "2026-12-15 10:22:00.0", "A B", "111111222222")
    mk = lambda **extra: parse_provider_transaction({**base, **extra})  # noqa: E731
    kw = dict(account_number="5500000001", account_reference="shop-001")
    assert belongs_to_shop_account(mk(), **kw)  # nothing contradicts -> ok
    assert belongs_to_shop_account(mk(product={"type": "RESERVED_ACCOUNT", "reference": "shop-001"}), **kw)
    assert not belongs_to_shop_account(mk(product={"type": "WEB_SDK", "reference": "x"}), **kw)
    assert not belongs_to_shop_account(mk(product={"type": "RESERVED_ACCOUNT", "reference": "other"}), **kw)
    assert not belongs_to_shop_account(mk(destinationAccountInformation={"accountNumber": "999"}), **kw)


def test_session_token_helpers() -> None:
    a, b = generate_session_token(), generate_session_token()
    assert a != b and len(a) >= 40
    assert hash_token(a) == hash_token(a) and hash_token(a) != hash_token(b) and len(hash_token(a)) == 64
    assert a not in hash_token(a)
    assert not verify_pin("1234", DUMMY_PIN_HASH) and verify_pin("0000", DUMMY_PIN_HASH)


def _payload(method: str, **extra: object) -> dict:
    return {
        "client_event_id": "evt-unit-0001", "payment_method": method, "total_amount_kobo": 150000,
        "items": [{"pack_code": "JOL-20261224-0001"}], "created_at": "2026-12-24T10:00:00+01:00", **extra,
    }


def test_order_payload_rules() -> None:
    ok = OrderSyncIn.model_validate(_payload("CASH", customer_name="  ", customer_phone="", payment_reference="zzz", external_order_ref="x"))
    assert ok.customer_name is None and ok.customer_phone is None and ok.payment_reference is None and ok.external_order_ref is None
    assert ok.order_source == "WALK_IN"
    # delivery apps
    app_order = OrderSyncIn.model_validate(_payload("PLATFORM", order_source="glovo", external_order_ref="G-1"))
    assert app_order.order_source == "GLOVO"  # normalised; whether it is a delivery app is checked against the table
    for bad in (
        _payload("PLATFORM", order_source="CHOWDECK"),
        _payload("PLATFORM", order_source="not valid!"),
        _payload("POS_CARD"),
        _payload("BANK_TRANSFER"),
        _payload("BANK_TRANSFER", is_offline=True, offline_transfer_session_id="123456"),  # session id alone is not enough
    ):
        with pytest.raises(ValidationError):
            OrderSyncIn.model_validate(bad)
    # transfer: sender name is enough, session id optional, empty session id becomes None
    t = OrderSyncIn.model_validate(_payload("BANK_TRANSFER", offline_sender_name="Ade", offline_transfer_session_id=""))
    assert t.offline_sender_name == "Ade" and t.offline_transfer_session_id is None


def test_inspection_output_redacts_card_tokens() -> None:
    fake = "not-a-real-token"  # placeholder only; never a real credential
    body = {
        "transactionReference": "MNFY|1",
        "cardDetails": {"cardToken": fake, "last4": "1234", "authorizationToken": fake},
        "items": [{"accessToken": fake, "amountPaid": 100}],
        "tokenized": True,
    }
    out = redact_sensitive(body)
    assert out["cardDetails"] == {"cardToken": REDACTED, "last4": "1234", "authorizationToken": REDACTED}
    assert out["items"] == [{"accessToken": REDACTED, "amountPaid": 100}]
    assert out["tokenized"] is True and out["transactionReference"] == "MNFY|1"  # useful fields survive
    assert fake not in repr(out) and fake in repr(body)  # input is not mutated


def test_source_code_slug() -> None:
    assert slugify_code("Food Co!") == "FOOD_CO" and slugify_code("  bolt   food ") == "BOLT_FOOD"
    assert slugify_code("!!") == "" and len(slugify_code("x" * 80)) == 32
