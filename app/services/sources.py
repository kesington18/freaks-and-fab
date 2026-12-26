"""Order sources (walk-in, phone, delivery apps): defaults and code generation."""

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OrderSource

# (code, name, is_platform, is_active)
DEFAULT_SOURCES: tuple[tuple[str, str, bool, bool], ...] = (
    ("WALK_IN", "Walk-in", False, True),
    ("PHONE_ORDER", "Phone order", False, True),
    ("CHOWDECK", "Chowdeck", True, True),
    ("GLOVO", "Glovo", True, True),
    ("BOLT_FOOD", "Bolt Food", True, True),
    ("JUMIA_FOOD", "Jumia Food", True, True),
    # Retired options, kept (inactive) so older orders still show a valid source.
    ("OWN_DELIVERY", "Own delivery", False, False),
    ("OTHER_APP", "Other app", True, False),
)


def slugify_code(name: str) -> str:
    """'Food Co!' -> 'FOOD_CO' (letters/digits/underscore, max 32). Empty if nothing usable remains."""
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")[:32]


async def ensure_default_sources(db: AsyncSession) -> None:
    existing = set((await db.execute(select(OrderSource.code))).scalars())
    for code, name, is_platform, is_active in DEFAULT_SOURCES:
        if code not in existing:
            db.add(OrderSource(id=uuid.uuid4(), code=code, name=name, is_platform=is_platform, is_active=is_active))
    await db.flush()
