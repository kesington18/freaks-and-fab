"""Single-use owner credential reset: the code is made in the app and finished in the Telegram bot.

State lives in memory on purpose. The code is valid for 10 minutes, the app already runs ONE worker (live feed),
and a restart simply cancels a half-finished reset. Only one reset can be open at a time (one shop owner).
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

CODE_TTL = timedelta(minutes=10)
VALUE_TTL = timedelta(minutes=10)
MAX_CODE_ATTEMPTS = 5


class Change(StrEnum):
    PIN = "PIN"
    USERNAME = "USERNAME"


class Stage(StrEnum):
    AWAITING_CODE = "AWAITING_CODE"
    AWAITING_VALUE = "AWAITING_VALUE"
    AWAITING_CONFIRM = "AWAITING_CONFIRM"


class CodeCheck(StrEnum):
    OK = "OK"
    WRONG = "WRONG"
    LOCKED = "LOCKED"  # too many wrong codes: the reset was cancelled
    NONE = "NONE"  # no reset waiting for a code


@dataclass
class PendingReset:
    user_id: uuid.UUID
    change: Change
    salt: str
    code_hash: str
    expires_at: datetime
    stage: Stage = Stage.AWAITING_CODE
    attempts: int = 0
    candidate: str | None = None


_pending: PendingReset | None = None


def _digest(salt: str, value: str) -> str:
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()


def start(user_id: uuid.UUID, change: Change, now: datetime) -> str:
    """Open a new reset (replacing any older one) and return the 6-digit code to show in the app."""
    global _pending
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(8)
    _pending = PendingReset(user_id, change, salt, _digest(salt, code), now + CODE_TTL)
    return code


def current(now: datetime) -> PendingReset | None:
    global _pending
    if _pending is not None and now >= _pending.expires_at:
        _pending = None
    return _pending


def cancel() -> bool:
    """True when a reset was open and is now cancelled."""
    global _pending
    had = _pending is not None
    _pending = None
    return had


def finish() -> None:
    global _pending
    _pending = None


def check_code(code: str, now: datetime) -> tuple[CodeCheck, int]:
    """Verify the code typed into the bot. Returns (result, tries left)."""
    global _pending
    p = current(now)
    if p is None or p.stage is not Stage.AWAITING_CODE:
        return CodeCheck.NONE, 0
    if hmac.compare_digest(_digest(p.salt, code), p.code_hash):
        p.stage = Stage.AWAITING_VALUE
        p.attempts = 0
        p.expires_at = now + VALUE_TTL
        return CodeCheck.OK, 0
    p.attempts += 1
    if p.attempts >= MAX_CODE_ATTEMPTS:
        _pending = None
        return CodeCheck.LOCKED, 0
    return CodeCheck.WRONG, MAX_CODE_ATTEMPTS - p.attempts


def set_candidate(value: str, now: datetime) -> bool:
    p = current(now)
    if p is None or p.stage is not Stage.AWAITING_VALUE:
        return False
    p.candidate = value
    p.stage = Stage.AWAITING_CONFIRM
    return True


def confirm(value: str, now: datetime) -> bool:
    """True when the confirmation matches. A mismatch sends the conversation back to asking for the value."""
    p = current(now)
    if p is None or p.stage is not Stage.AWAITING_CONFIRM or p.candidate is None:
        return False
    if hmac.compare_digest(p.candidate.encode(), value.encode()):
        return True
    reopen_value(now)
    return False


def reopen_value(now: datetime) -> None:
    p = current(now)
    if p is not None:
        p.candidate = None
        p.stage = Stage.AWAITING_VALUE
