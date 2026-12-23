"""Login / logout. A PIN is exchanged once for a random bearer token (stored hashed)."""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import delete, select

from app.config import get_settings
from app.deps import CurrentAuth, DbSession
from app.models import AuditAction, AuditSeverity, AuthSession, User, utcnow
from app.schemas import LoginIn, LoginOut, MeOut
from app.security import DUMMY_PIN_HASH, generate_session_token, hash_token, verify_pin_async
from app.services.audit import write_audit

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=LoginOut)
async def login(body: LoginIn, db: DbSession) -> LoginOut:
    settings = get_settings()
    now = utcnow()
    user = (
        await db.execute(select(User).where(User.username == body.username.strip()).with_for_update())
    ).scalar_one_or_none()

    if user is not None and user.locked_until is not None and user.locked_until > now:
        retry_after = int((user.locked_until - now).total_seconds()) + 1
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts; try again later",
            headers={"Retry-After": str(retry_after)},
        )

    # Always run one bcrypt verify so unknown usernames take as long as real ones.
    pin_ok = await verify_pin_async(body.pin, user.pin_hash if user is not None else DUMMY_PIN_HASH)
    if user is None or not user.is_active or not pin_ok:
        if user is not None:
            user.failed_pin_attempts += 1
            if user.failed_pin_attempts >= settings.pin_max_failures:
                user.failed_pin_attempts = 0
                user.locked_until = now + timedelta(seconds=settings.pin_lockout_seconds)
                await write_audit(
                    db,
                    action=AuditAction.LOGIN_LOCKED_OUT,
                    severity=AuditSeverity.WARNING,
                    entity_type="User",
                    entity_id=user.id,
                    details={"username": user.username, "locked_seconds": settings.pin_lockout_seconds},
                )
            await db.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    user.failed_pin_attempts = 0
    user.locked_until = None
    token = generate_session_token()
    expires_at = now + timedelta(hours=settings.session_ttl_hours)
    db.add(
        AuthSession(
            user_id=user.id,
            token_hash=hash_token(token),
            client_label=body.device_label,
            expires_at=expires_at,
        )
    )
    await db.execute(delete(AuthSession).where(AuthSession.expires_at < now - timedelta(days=7)))
    await db.commit()
    return LoginOut(
        token=token,
        expires_at=expires_at,
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
    )


@router.get("/me", response_model=MeOut)
async def me(ctx: CurrentAuth) -> MeOut:
    u = ctx.user
    return MeOut(
        user_id=u.id,
        username=u.username,
        full_name=u.full_name,
        role=u.role,
        session_expires_at=ctx.session.expires_at,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(ctx: CurrentAuth, db: DbSession) -> Response:
    ctx.session.revoked_at = utcnow()
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
