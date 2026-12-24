"""FastAPI dependencies: session auth (HttpOnly cookie or bearer token) and role checks."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import SESSION_COOKIE_NAME, get_settings
from app.database import get_db
from app.models import AuthSession, User, UserRole, utcnow
from app.security import hash_token

DbSession = Annotated[AsyncSession, Depends(get_db)]

_bearer = HTTPBearer(auto_error=False, description="Token returned by POST /api/v1/auth/login (dev / tooling)")
_LAST_USED_WRITE_GAP = timedelta(seconds=60)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "fab-pwa"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True, slots=True)
class AuthContext:
    user: User
    session: AuthSession


async def get_auth_context(
    request: Request,
    db: DbSession,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session_cookie: Annotated[str | None, Cookie(alias=SESSION_COOKIE_NAME)] = None,
) -> AuthContext:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired session",
        headers={"WWW-Authenticate": "Bearer"},
    )
    token: str | None = None
    via_cookie = False
    if creds is not None and creds.scheme.lower() == "bearer" and creds.credentials:
        token = creds.credentials
    elif session_cookie:
        token, via_cookie = session_cookie, True
    if token is None:
        raise unauthorized

    if via_cookie and request.method not in SAFE_METHODS:
        # Browsers attach cookies automatically, so a state-changing request must also prove it came from
        # our PWA: a custom header (a cross-site page cannot add it without a CORS pre-flight, which our
        # allow-list refuses) and, when present, an allow-listed Origin.
        origin = request.headers.get("origin")
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE or (
            origin is not None and origin not in get_settings().cors_origins
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="CSRF check failed")

    now = utcnow()
    row = (
        await db.execute(
            select(AuthSession, User)
            .join(User, User.id == AuthSession.user_id)
            .where(
                AuthSession.token_hash == hash_token(token),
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
