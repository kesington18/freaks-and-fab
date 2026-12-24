"""Bring an EXISTING database (e.g. Supabase) from Slice 1.5 up to Slice 1.6. Safe to run twice.

    python -m scripts.migrate_slice_1_6

Adds order source / delivery-app / customer-name / card-reference columns, lets a voided order release
its packs back to the shelf, and relaxes the transfer rule (sender name required, session id optional).
"""

import asyncio

from sqlalchemy import text

from app.database import engine
from app.models import Base

STATEMENTS = (
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_source VARCHAR(32) NOT NULL DEFAULT 'WALK_IN'",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS external_order_ref VARCHAR(64)",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_name VARCHAR(120)",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_reference VARCHAR(64)",
    "CREATE INDEX IF NOT EXISTS ix_orders_order_source ON orders (order_source)",
    # A voided order can release its packs: uniqueness now applies to ACTIVE order lines only.
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS released_at TIMESTAMP WITH TIME ZONE",
    "ALTER TABLE order_items DROP CONSTRAINT IF EXISTS uq_order_items_qr_pack_id",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_order_items_active_pack ON order_items (qr_pack_id) WHERE released_at IS NULL",
    # Payment-proof rules. NOT VALID = enforced for new rows, old test rows are left alone.
    "ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_offline_transfer_fields_required",
    "ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_transfer_sender_required",
    "ALTER TABLE orders ADD CONSTRAINT ck_orders_transfer_sender_required CHECK "
    "(payment_method <> 'BANK_TRANSFER' OR btrim(coalesce(offline_sender_name, '')) <> '') NOT VALID",
    "ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_platform_ref_required",
    "ALTER TABLE orders ADD CONSTRAINT ck_orders_platform_ref_required CHECK "
    "(payment_method <> 'PLATFORM' OR btrim(coalesce(external_order_ref, '')) <> '') NOT VALID",
    "ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_card_ref_required",
    "ALTER TABLE orders ADD CONSTRAINT ck_orders_card_ref_required CHECK "
    "(payment_method <> 'POS_CARD' OR btrim(coalesce(payment_reference, '')) <> '') NOT VALID",
)


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for statement in STATEMENTS:
            await conn.execute(text(statement))
            print("ok:", statement[:100])
    await engine.dispose()
    print("Slice 1.6 migration complete.")


asyncio.run(main())
