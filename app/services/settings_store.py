"""Shop-wide settings the owner controls (currently the till float)."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ShopSettings


async def get_opening_float(db: AsyncSession) -> int:
    value = (await db.execute(select(ShopSettings.opening_float_kobo).where(ShopSettings.id == 1))).scalar_one_or_none()
    return int(value or 0)


async def set_opening_float(db: AsyncSession, kobo: int) -> None:
    stmt = pg_insert(ShopSettings).values(id=1, opening_float_kobo=kobo)
    await db.execute(stmt.on_conflict_do_update(index_elements=["id"], set_={"opening_float_kobo": kobo}))
