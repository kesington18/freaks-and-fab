"""PIN hashing, HMAC verification and Nigerian phone normalisation."""

import asyncio
import hashlib
import hmac
import re
import secrets

from passlib.context import CryptContext

from app.config import get_settings

_PIN_RE = re.compile(r"^\d{4}$")
_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=get_settings().bcrypt_rounds)


def hash_pin(pin: str) -> str:
    if not _PIN_RE.fullmatch(pin):
        raise ValueError("PIN must be exactly 4 digits")
    return _pwd.hash(pin)


def verify_pin(pin: str, pin_hash: str) -> bool:
    if not _PIN_RE.fullmatch(pin):
        return False
    return bool(_pwd.verify(pin, pin_hash))


# Verified against when a username does not exist, so unknown users cost the same time as real ones.
DUMMY_PIN_HASH = hash_pin("0000")


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Only this SHA-256 is stored; a database leak does not leak usable tokens."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def verify_pin_async(pin: str, pin_hash: str) -> bool:
    """bcrypt is CPU-bound; keep it off the event loop."""
    return await asyncio.to_thread(verify_pin, pin, pin_hash)


def compute_hmac_sha512(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()


def verify_hmac_sha512(raw_body: bytes, signature: str, secret: str) -> bool:
    """Constant-time check of a hex HMAC-SHA512 signature over the *raw* request body."""
    if not secret or not signature:
        return False
    expected = compute_hmac_sha512(raw_body, secret)
    return hmac.compare_digest(expected, signature.strip().lower())


def normalize_ng_phone(raw: str) -> str:
    """Return a Nigerian mobile number as E.164 `+234XXXXXXXXXX`, or raise ValueError.

    Accepts: 08012345678, 8012345678, 2348012345678, +2348012345678, 0801 234 5678.
    """
    digits = re.sub(r"[\s\-().]", "", raw.strip())
    if digits.startswith("+"):
        digits = digits[1:]
    if not digits.isdigit():
        raise ValueError("phone number contains non-digit characters")
    if digits.startswith("234") and len(digits) == 13:
        national = digits[3:]
    elif digits.startswith("0") and len(digits) == 11:
        national = digits[1:]
    elif len(digits) == 10:
        national = digits
    else:
        raise ValueError("not a valid Nigerian phone number")
    if national[0] not in "789":
        raise ValueError("not a valid Nigerian mobile number")
    return f"+234{national}"
