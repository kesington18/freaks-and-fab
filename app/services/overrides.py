"""Owner-PIN step-up verification for spoil / void / manual-confirm actions."""

from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import AuditAction, AuditSeverity, User, UserRole, lock_row, utcnow
from app.security import verify_pin_async
from app.services.audit import write_audit
from app.services.notifier import notify_owner


async def verify_owner_override(db: AsyncSession, acting: User, owner_pin: str) -> User:
    """Return the owner whose PIN matches `owner_pin`, or raise 403 / 429.

    * An OWNER acting on their own session must type their OWN PIN again (step-up).
    * Anyone else (a cashier at the till) needs the PIN of any active owner.
    Wrong attempts are counted on the ACTING user and lock them out for `pin_lockout_seconds`;
    each failure writes a HIGH audit row. The caller continues in the same transaction.
    """
    settings = get_settings()
    now = utcnow()
    actor = await lock_row(db, User, acting.id)
    if actor is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")
    if actor.override_locked_until is not None and actor.override_locked_until > now:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "OVERRIDE_LOCKED", "message": "Too many wrong owner PINs; try again later"},
        )

    if actor.role is UserRole.OWNER:
        candidates = [actor]
    else:
        candidates = list(
            (
                await db.execute(
                    select(User).where(User.role == UserRole.OWNER, User.is_active.is_(True)).order_by(User.username)
                )
            ).scalars()
        )
    for owner in candidates:
        if await verify_pin_async(owner_pin, owner.pin_hash):
            actor.override_failed_attempts = 0
            actor.override_locked_until = None
            return owner

    actor.override_failed_attempts += 1
    locked = actor.override_failed_attempts >= settings.pin_max_failures
    if locked:
        actor.override_failed_attempts = 0
        actor.override_locked_until = now + timedelta(seconds=settings.pin_lockout_seconds)
    await write_audit(
        db,
        action=AuditAction.OWNER_PIN_FAILED,
        severity=AuditSeverity.HIGH,
        actor_user_id=actor.id,
        entity_type="User",
        entity_id=actor.id,
        details={"locked_out": locked},
    )
    await db.commit()
    if locked:
        notify_owner(f"🔒 {actor.full_name} entered a wrong owner PIN {settings.pin_max_failures} times and is locked out")
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail={"code": "OWNER_PIN_INVALID", "message": "Owner PIN not accepted"},
    )
