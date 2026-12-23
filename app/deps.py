"""FastAPI dependencies: bearer-token sessions and role checks."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import AuthSession, User, UserRole, utcnow
from app.security import hash_token

DbSession = Annotated[AsyncSession, Depends(get_db)]

_bearer = HTTPBearer(auto_error=False, description="Token returned by POST /api/v1/auth/login")
_LAST_USED_WRITE_GAP = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class AuthContext:
    user: User
    session: AuthSession


async def get_auth_context(
    db: DbSession,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthContext:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired session",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise unauthorized
    now = utcnow()
    row = (
        await db.execute(
            select(AuthSession, User)
            .join(User, User.id == AuthSession.user_id)
            .where(
                AuthSession.token_hash == hash_token(creds.credentials),
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
            )
        )
    ).one_or_none()
    if row is None:
        raise unauthorized
    session, user = row
    if not user.is_active:
        raise unauthorized
    if session.last_used_at is None or now - session.last_used_at > _LAST_USED_WRITE_GAP:
        session.last_used_at = now  # throttled: at most one write per minute per session
        await db.commit()
    return AuthContext(user=user, session=session)


async def get_current_user(ctx: Annotated[AuthContext, Depends(get_auth_context)]) -> User:
    return ctx.user


CurrentUser = Annotated[User, Depends(get_current_user)]
CurrentAuth = Annotated[AuthContext, Depends(get_auth_context)]


async def require_owner(user: CurrentUser) -> User:
    if user.role is not UserRole.OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Owner access required")
    return user


OwnerUser = Annotated[User, Depends(require_owner)]
