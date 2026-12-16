"""FastAPI application entry point.  Run: uvicorn app.main:app --reload"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.config import get_settings
from app.database import SessionLocal, engine
from app.routers import pos, webhooks
from app.services.moniepoint_reconciler import close_moniepoint_client, reconcile_pending_orders

logger = logging.getLogger("app.reconcile_poller")


async def _poll_forever() -> None:
    interval = get_settings().reconcile_poll_interval_seconds
    while True:
        try:
            examined = await reconcile_pending_orders(SessionLocal)
            if examined:
                logger.info("reconcile pass examined %d order(s)", examined)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("reconcile pass failed")
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    task = asyncio.create_task(_poll_forever(), name="reconcile-poller")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await close_moniepoint_client()
        await engine.dispose()


app = FastAPI(title="freaks-and-fab POS API", version="0.1.0", lifespan=lifespan)

API_PREFIX = "/api/v1"
app.include_router(pos.router, prefix=API_PREFIX)
app.include_router(pos.shifts_router, prefix=API_PREFIX)
app.include_router(webhooks.router, prefix=API_PREFIX)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
