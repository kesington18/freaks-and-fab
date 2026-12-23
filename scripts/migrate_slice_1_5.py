"""Bring an EXISTING database (e.g. your Supabase project) up to Slice 1.5. Safe to run twice.

    python -m scripts.migrate_slice_1_5

Creates the new `auth_sessions` table and adds the lockout columns to `users`. Fresh databases
created with `scripts.bootstrap_dev` already have all of this.
"""

import asyncio

from sqlalchemy import text

from app.database import engine
from app.models import Base

STATEMENTS = (
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS failed_pin_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP WITH TIME ZONE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS override_failed_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS override_locked_until TIMESTAMP WITH TIME ZONE",
    # Supabase exposes `public` through its REST API: keep the new table closed to it.
    "ALTER TABLE auth_sessions ENABLE ROW LEVEL SECURITY",
)


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # creates only missing tables (auth_sessions)
        for statement in STATEMENTS:
            await conn.execute(text(statement))
            print("ok:", statement)
    await engine.dispose()
    print("Slice 1.5 migration complete.")


asyncio.run(main())
