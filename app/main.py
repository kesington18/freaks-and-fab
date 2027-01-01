"""FastAPI application entry point.  Run: uvicorn app.main:app --reload"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import SessionLocal, engine
from app.routers import auth, owner, pos, webhooks
from app.services.moniepoint_reconciler import close_moniepoint_client, reconcile_pending_orders
from app.services.telegram_bot import bot_enabled, run_bot

logger = logging.getLogger("app.reconcile_poller")
settings = get_settings()
PRODUCTION = settings.environment.lower() == "production"


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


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
    task: asyncio.Task[None] | None = None
    bot_task: asyncio.Task[None] | None = None
    if get_settings().payment_gateway_enabled:
        task = asyncio.create_task(_poll_forever(), name="reconcile-poller")
    if bot_enabled():  # the owner's Telegram bot (long polling); run ONE instance per bot token
        bot_task = asyncio.create_task(run_bot(), name="telegram-bot")
    try:
        yield
    finally:
        if bot_task is not None:
            bot_task.cancel()
            with suppress(asyncio.CancelledError):
                await bot_task
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await close_moniepoint_client()
        await engine.dispose()


app = FastAPI(
    title="freaks-and-fab POS API",
    version="0.2.0",
    lifespan=lifespan,
    docs_url=None if PRODUCTION else "/docs",
    redoc_url=None if PRODUCTION else "/redoc",
    openapi_url=None if PRODUCTION else "/openapi.json",
)


@app.middleware("http")
async def limit_body_size(request: Request, call_next):  # type: ignore[no-untyped-def]
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > settings.max_request_body_bytes:
        return JSONResponse({"detail": "Request body too large"}, status_code=413)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/assets/"):
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")  # hashed file names
    else:
        response.headers.setdefault("Cache-Control", "no-store")
    if PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


if settings.allowed_hosts.strip():
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_csv(settings.allowed_hosts))

# Added last so it is the outermost layer: pre-flights and error responses get CORS headers too.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,  # the PWA's session cookie (HttpOnly); origins are an explicit allow-list
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
    max_age=600,
)

API_PREFIX = "/api/v1"
app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(pos.router, prefix=API_PREFIX)
app.include_router(pos.shifts_router, prefix=API_PREFIX)
app.include_router(owner.router, prefix=API_PREFIX)
app.include_router(webhooks.router, prefix=API_PREFIX)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


# --- the installable web app (web/dist), served from the same site as the API ---------------------
WEB_DIST = Path(settings.web_dist_dir).resolve()
if (WEB_DIST / "index.html").is_file():
    if (WEB_DIST / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def web_app(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, detail="Not found")  # a wrong API URL must not return the web page
        candidate = (WEB_DIST / path).resolve()
        if path and candidate.is_file() and WEB_DIST in candidate.parents:
            return FileResponse(candidate, headers={"Cache-Control": "no-cache"})  # sw.js, manifest, icons
        return FileResponse(WEB_DIST / "index.html", headers={"Cache-Control": "no-cache"})  # client-side routes
