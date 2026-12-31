"""Bring an EXISTING database from Slice 1.7 up to Slice 1.8. Safe to run twice.

    python -m scripts.migrate_slice_1_8

Adds the `shop_settings` table (the owner's till float) and keeps it closed to Supabase's public API.
"""

import asyncio

from sqlalchemy import text

from app.database import engine
from app.models import Base

STATEMENTS = (
    "ALTER TABLE shop_settings ENABLE ROW LEVEL SECURITY",
    "INSERT INTO shop_settings (id, opening_float_kobo) VALUES (1, 0) ON CONFLICT (id) DO NOTHING",
)


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # creates only missing tables (shop_settings)
        for statement in STATEMENTS:
            await conn.execute(text(statement))
            print("ok:", statement)
    await engine.dispose()
    print("Slice 1.8 migration complete.")


asyncio.run(main())
