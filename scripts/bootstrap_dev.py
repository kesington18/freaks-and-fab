"""Dev bootstrap: create tables (incl. the audit_logs append-only trigger) and seed users + a menu item.

    python -m scripts.bootstrap_dev

Use Alembic for real environments; copy the two audit_logs trigger statements from
`app/models.py` (AUDIT_FN_DDL / AUDIT_TRIGGER_DDL) into your first migration.
"""

import asyncio
import os
import uuid

from sqlalchemy import select

from app.database import SessionLocal, engine
from app.models import Base, MenuItem, User, UserRole
from app.security import hash_pin
from app.services.sources import ensure_default_sources


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    owner_pin = os.environ.get("SEED_OWNER_PIN", "")
    staff_pin = os.environ.get("SEED_STAFF_PIN", "")
    if not (owner_pin.isdigit() and len(owner_pin) == 4 and staff_pin.isdigit() and len(staff_pin) == 4):
        raise SystemExit("Set SEED_OWNER_PIN and SEED_STAFF_PIN to 4-digit values.")

    async with SessionLocal() as db:
        await ensure_default_sources(db)
        await db.commit()
        if (await db.execute(select(User).limit(1))).scalar_one_or_none() is None:
            owner = User(id=uuid.uuid4(), username="owner", full_name="Shop Owner", role=UserRole.OWNER, pin_hash=hash_pin(owner_pin))
            staff = User(id=uuid.uuid4(), username="staff1", full_name="Staff One", role=UserRole.STAFF, pin_hash=hash_pin(staff_pin))
            db.add_all([owner, staff, MenuItem(id=uuid.uuid4(), code="JOL", name="Jollof Rice & Chicken", price_kobo=250_000)])
            await db.commit()
            print(f"owner id: {owner.id}\nstaff id: {staff.id}")
        else:
            print("users already exist; nothing seeded")
    await engine.dispose()


asyncio.run(main())
