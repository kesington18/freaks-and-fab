"""Reset PINs and clear lockouts.   set OWNER_PIN=1234 & set STAFF_PIN=5678 & python -m scripts.reset_pins

Also unlocks the account and ends all of its login sessions, so a forgotten or stolen token stops working.
"""

import asyncio
import os

from sqlalchemy import select, update

from app.database import SessionLocal, engine
from app.models import AuthSession, User, utcnow
from app.security import hash_pin


async def main() -> None:
    pins = {"owner": os.environ.get("OWNER_PIN", ""), "staff1": os.environ.get("STAFF_PIN", "")}
    async with SessionLocal() as db:
        for username, pin in pins.items():
            if not pin:
                continue
            user = (await db.execute(select(User).where(User.username == username))).scalar_one()
            user.pin_hash = hash_pin(pin)
            user.failed_pin_attempts = 0
            user.locked_until = None
            user.override_failed_attempts = 0
            user.override_locked_until = None
            await db.execute(
                update(AuthSession)
                .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )
            print(f"{username}: id {user.id}, PIN updated, unlocked, sessions ended")
        await db.commit()
    await engine.dispose()


asyncio.run(main())
