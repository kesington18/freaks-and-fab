"""Bring an EXISTING database from Slice 1.6 up to Slice 1.7. Safe to run twice.

    python -m scripts.migrate_slice_1_7

Order sources become a table the shop can extend (staff/owner add delivery apps); orders point at it.
"""

import asyncio

from sqlalchemy import text

from app.database import engine
from app.models import Base
from app.services.sources import DEFAULT_SOURCES

STATEMENTS = (
    "ALTER TABLE order_sources ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE orders DROP CONSTRAINT IF EXISTS fk_orders_order_source_order_sources",
    "ALTER TABLE orders ADD CONSTRAINT fk_orders_order_source_order_sources "
    "FOREIGN KEY (order_source) REFERENCES order_sources (code)",
)


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # creates order_sources
        for code, name, is_platform, is_active in DEFAULT_SOURCES:
            await conn.execute(
                text(
                    "INSERT INTO order_sources (id, code, name, is_platform, is_active) "
                    "VALUES (gen_random_uuid(), :code, :name, :p, :a) ON CONFLICT (code) DO NOTHING"
                ),
                {"code": code, "name": name, "p": is_platform, "a": is_active},
            )
        print("ok: default order sources seeded")
        for statement in STATEMENTS:
            await conn.execute(text(statement))
            print("ok:", statement[:100])
    await engine.dispose()
    print("Slice 1.7 migration complete.")


asyncio.run(main())
