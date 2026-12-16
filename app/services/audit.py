"""Append-only audit trail helper."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditAction, AuditLog, AuditSeverity


async def write_audit(
    db: AsyncSession,
    *,
    action: AuditAction,
    severity: AuditSeverity,
    entity_type: str,
    entity_id: str | uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    approved_by_owner_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    """Stage an audit row in the caller's transaction (flushed, NOT committed)."""
    entry = AuditLog(
        id=uuid.uuid4(),
        action=action,
        severity=severity,
        actor_user_id=actor_user_id,
        approved_by_owner_id=approved_by_owner_id,
        entity_type=entity_type,
        entity_id=str(entity_id),
        details=details or {},
    )
    db.add(entry)
    await db.flush()
    return entry
