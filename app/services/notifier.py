"""Fire-and-forget Telegram alerts to the owner. Does nothing until a bot token + chat id are set."""

import asyncio
import logging

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task[None]] = set()


async def _post_telegram(text: str) -> None:
    settings = get_settings()
    token = settings.telegram_bot_token.get_secret_value()
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": settings.telegram_owner_chat_id, "text": text},
        )
        response.raise_for_status()


def notify_owner(text: str) -> None:
    """Schedule a Telegram message; never raises and never blocks the request."""
    settings = get_settings()
    if not (settings.telegram_bot_token.get_secret_value() and settings.telegram_owner_chat_id):
        return

    async def _run() -> None:
        try:
            await _post_telegram(text)
        except Exception as exc:  # noqa: BLE001 - the message is best-effort; the URL holds the token
            logger.warning("telegram alert failed: %s", type(exc).__name__)

    task = asyncio.get_running_loop().create_task(_run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
