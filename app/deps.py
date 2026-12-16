"""FastAPI dependencies: PIN-header authentication and role checks."""

import time
import uuid
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import User, UserRole
from app.security import verify_pin_async

DbSession = Annotated[AsyncSession, Depends(get_db)]

# user_id -> (consecutive failures, locked-until monotonic timestamp). Per-process; put the
# API behind a rate-limiting proxy as well if you run several workers.
_failures: dict[uuid.UUID, tuple[int, float]] = {}


async def get_current_user(
    db: DbSession,
    x_user_id: Annotated[uuid.UUID, Header(alias="X-User-Id")],
    x_user_pin: Annotated[str, Header(alias="X-User-Pin")],
) -> User:
    settings = get_settings()
    now = time.monotonic()
    fails, locked_until = _failures.get(x_user_id, (0, 0.0))
    if locked_until > now:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many failed attempts; try later")

    user = await db.get(User, x_user_id)
    ok = user is not None and user.is_active and await verify_pin_async(x_user_pin, user.pin_hash)
    if not ok or user is None:
        fails += 1
        if fails >= settings.pin_max_failures:
            _failures[x_user_id] = (0, now + settings.pin_lockout_seconds)
        else:
            _failures[x_user_id] = (fails, 0.0)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    _failures.pop(x_user_id, None)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_owner(user: CurrentUser) -> User:
    if user.role is not UserRole.OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Owner access required")
    return user


OwnerUser = Annotated[User, Depends(require_owner)]
