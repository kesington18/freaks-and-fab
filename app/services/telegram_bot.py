"""Telegram bot for the owner: live commands and the credential-reset conversation.

Long polling (getUpdates) means no public URL or https is needed. Only the owner's PRIVATE chat
(TELEGRAM_OWNER_CHAT_ID) is ever answered; everything else is ignored. Run ONE instance per bot token:
a second poller (for example Docker and a dev server at once) makes Telegram answer 409 to one of them.
"""

import asyncio
import logging
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.database import SessionLocal
from app.models import AuditAction, AuditSeverity, AuthSession, User, UserRole, lock_row, utcnow
from app.routers.owner import _is_weak_pin, daily_summary, pending_payments, recent_orders
from app.security import hash_pin
from app.services import credential_reset
from app.services.announce import METHOD_LABEL
from app.services.audit import write_audit
from app.services.credential_reset import Change, CodeCheck
from app.services.qr_generator import format_naira

logger = logging.getLogger("app.telegram_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs request URLs, and the URL holds the bot token

LONG_POLL_SECONDS = 25
CODE_RE = re.compile(r"^\d{6}$")
PIN_RE = re.compile(r"^\d{4}$")
USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,32}$")
_LABELS = {m.value: label for m, label in METHOD_LABEL.items()}

HELP = (
    "Freaks & Fab owner bot\n\n"
    "/today - today's sales\n"
    "/pending - payments waiting for you\n"
    "/recent - the latest orders\n"
    "/cancel - stop a username/PIN change\n\n"
    "To change your username or PIN: open Setup in the app, tap the change button, enter your PIN, "
    "then send me the 6-digit code it shows. Confirming a payment or voiding an order is done in the app."
)


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    delete_incoming: bool = False  # remove the owner's message afterwards (it held a code or a PIN)


def bot_enabled() -> bool:
    s = get_settings()
    return bool(s.telegram_bot_token.get_secret_value() and s.telegram_owner_chat_id.strip())


def _money(kobo: int) -> str:
    return f"₦{format_naira(kobo)}"


# --------------------------------------------------------------------------- read-only commands
async def _cmd_today() -> str:
    async with SessionLocal() as db:
        s = await daily_summary(db, None, None)  # type: ignore[arg-type]
    lines = [
        f"📊 Today ({s.day})",
        f"Completed: {s.completed_orders} orders, {_money(s.completed_total_kobo)}",
        f"Waiting for you: {s.pending_orders} orders, {_money(s.pending_total_kobo)}",
        f"Voided: {s.voided_orders}",
    ]
    if s.by_method:
        lines += ["", "By payment:"]
        lines += [f"• {_LABELS.get(k, k)}: {_money(v)}" for k, v in sorted(s.by_method.items(), key=lambda kv: -kv[1])]
    if s.by_source:
        lines += ["", "By source:"]
        lines += [f"• {k.replace('_', ' ').title()}: {_money(v)}" for k, v in sorted(s.by_source.items(), key=lambda kv: -kv[1])]
    return "\n".join(lines)


async def _cmd_pending() -> str:
    async with SessionLocal() as db:
        p = await pending_payments(db, None)  # type: ignore[arg-type]
    if p.count == 0:
        return "✅ Nothing is waiting for you."
    lines = [f"⏳ {p.count} waiting, {_money(p.total_kobo)}"]
    for x in p.payments[:10]:
        who = x.offline_sender_name or x.customer_name or "customer"
        ref = x.payment_reference or x.offline_transfer_session_id
        label = _LABELS.get(x.payment_method.value, x.payment_method.value)
        lines.append(
            f"• {_money(x.total_amount_kobo)} {label} from {who}, cashier {x.staff_name}, {x.age_minutes} min ago"
            + (f" (ref {ref})" if ref else "")
        )
    lines.append(f"…and {p.count - 10} more." if p.count > 10 else "")
    lines.append("Open the app to confirm or void (needs your PIN).")
    return "\n".join(line for line in lines if line)


async def _cmd_recent() -> str:
    async with SessionLocal() as db:
        rows = await recent_orders(db, None, 8, None, None)  # type: ignore[arg-type]
    if not rows:
        return "No orders yet."
    tz = ZoneInfo(get_settings().shop_timezone)
    lines = ["🧾 Latest orders"]
    for o in rows:
        when = o.created_at.astimezone(tz).strftime("%d %b %H:%M")
        label = _LABELS.get(o.payment_method.value, o.payment_method.value)
        lines.append(
            f"• {when} {_money(o.total_amount_kobo)} {label}, {o.order_source.replace('_', ' ').title()}, "
            f"{o.status.value.replace('_', ' ').lower()}, {o.staff_name}"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- credential changes (database)
async def _audit(user_id: uuid.UUID, action: AuditAction, severity: AuditSeverity, details: dict[str, Any]) -> None:
    async with SessionLocal() as db:
        await write_audit(
            db,
            action=action,
            severity=severity,
            actor_user_id=user_id,
            entity_type="User",
            entity_id=user_id,
            details=details,
        )
        await db.commit()


async def _apply_pin(user_id: uuid.UUID, pin: str) -> bool:
    new_hash = await asyncio.to_thread(hash_pin, pin)  # bcrypt is CPU-bound
    async with SessionLocal() as db:
        user = await lock_row(db, User, user_id)
        if user is None or user.role is not UserRole.OWNER or not user.is_active:
            return False
        user.pin_hash = new_hash
        user.failed_pin_attempts = 0
        user.locked_until = None
        user.override_failed_attempts = 0
        user.override_locked_until = None
        await db.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        await write_audit(
            db,
            action=AuditAction.OWNER_CREDENTIALS_CHANGED,
            severity=AuditSeverity.WARNING,
            actor_user_id=user.id,
            approved_by_owner_id=user.id,
            entity_type="User",
            entity_id=user.id,
            details={"changed": "PIN", "via": "telegram"},
        )
        await db.commit()
    return True


async def _apply_username(user_id: uuid.UUID, username: str) -> str:
    """Returns "ok", "taken" or "missing"."""
    async with SessionLocal() as db:
        taken = (await db.execute(select(User.id).where(User.username == username, User.id != user_id))).first()
        if taken is not None:
            return "taken"
        user = await lock_row(db, User, user_id)
        if user is None or user.role is not UserRole.OWNER or not user.is_active:
            return "missing"
        old = user.username
        user.username = username
        await write_audit(
            db,
            action=AuditAction.OWNER_CREDENTIALS_CHANGED,
            severity=AuditSeverity.WARNING,
            actor_user_id=user.id,
            approved_by_owner_id=user.id,
            entity_type="User",
            entity_id=user.id,
            details={"changed": "USERNAME", "from": old, "to": username, "via": "telegram"},
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return "taken"
    return "ok"


# --------------------------------------------------------------------------- conversation
def _ask_for(change: Change) -> str:
    return "new 4-digit PIN" if change is Change.PIN else "new username (3-32 characters: a-z, 0-9, . _ -)"


async def _handle_code(text: str, now: datetime) -> Reply:
    if not CODE_RE.fullmatch(text):
        return Reply("Send the 6-digit code shown in the app, or /cancel.")
    before = credential_reset.current(now)
    result, left = credential_reset.check_code(text, now)
    if result is CodeCheck.OK and before is not None:
        return Reply(f"✅ Code accepted. Send your {_ask_for(before.change)}. /cancel to stop.", delete_incoming=True)
    if result is CodeCheck.WRONG:
        return Reply(f"❌ Wrong code. {left} tries left.", delete_incoming=True)
    if result is CodeCheck.LOCKED:
        if before is not None:
            await _audit(before.user_id, AuditAction.TELEGRAM_RESET_FAILED, AuditSeverity.HIGH, {"reason": "too many wrong codes"})
        return Reply("🚫 Too many wrong codes. This change was cancelled. Start again in the app.")
    return Reply("That code is no longer valid. Start again in the app.")


async def _handle_value(p: credential_reset.PendingReset, text: str, now: datetime) -> Reply:
    if p.change is Change.PIN:
        if not PIN_RE.fullmatch(text):
            return Reply("A PIN is exactly 4 digits. Send it again.", delete_incoming=True)
        if _is_weak_pin(text):
            return Reply("That PIN is too easy to guess (like 1111 or 1234). Choose another.", delete_incoming=True)
        credential_reset.set_candidate(text, now)
        return Reply("Send the same PIN once more to confirm.", delete_incoming=True)
    username = text.lower()
    if not USERNAME_RE.fullmatch(username):
        return Reply("Use 3-32 characters: lowercase letters, digits, . _ -")
    credential_reset.set_candidate(username, now)
    return Reply(f"New username: {username}\nSend it once more to confirm.")


async def _handle_confirm(p: credential_reset.PendingReset, text: str, now: datetime) -> Reply:
    is_pin = p.change is Change.PIN
    value = text if is_pin else text.lower()
    if not credential_reset.confirm(value, now):
        return Reply(
            f"That did not match, so nothing was changed. Send your {_ask_for(p.change)} again.", delete_incoming=is_pin
        )
    user_id = p.user_id
    if is_pin:
        ok = await _apply_pin(user_id, value)
        credential_reset.finish()
        if not ok:
            return Reply("⚠️ Could not change the PIN. Nothing was changed.", delete_incoming=True)
        return Reply("✅ PIN changed. You were signed out of the app; sign in with your new PIN.", delete_incoming=True)
    outcome = await _apply_username(user_id, value)
    if outcome == "taken":
        credential_reset.reopen_value(now)
        return Reply("That username is already taken. Send a different one.")
    credential_reset.finish()
    if outcome != "ok":
        return Reply("⚠️ Could not change the username. Nothing was changed.")
    return Reply(f"✅ Username changed. Sign in as {value} next time.")


async def respond(text: str) -> Reply:
    """The bot's answer to one message from the owner's chat."""
    now = utcnow()
    text = text.strip()
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            return Reply(HELP)
        if cmd == "/cancel":
            return Reply("Cancelled. Nothing was changed." if credential_reset.cancel() else "Nothing to cancel.")
        if cmd == "/today":
            return Reply(await _cmd_today())
        if cmd == "/pending":
            return Reply(await _cmd_pending())
        if cmd == "/recent":
            return Reply(await _cmd_recent())
        return Reply("I do not know that command. Send /help.")
    pending = credential_reset.current(now)
    if pending is None:
        return Reply("Send /help to see what I can do.")
    if pending.stage is credential_reset.Stage.AWAITING_CODE:
        return await _handle_code(text, now)
    if pending.stage is credential_reset.Stage.AWAITING_VALUE:
        return await _handle_value(pending, text, now)
    return await _handle_confirm(pending, text, now)


# --------------------------------------------------------------------------- Telegram transport
async def _handle_update(client: httpx.AsyncClient, base: str, update_: dict[str, Any]) -> None:
    msg = update_.get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("text"), str):
        return
    chat = msg.get("chat") or {}
    if str(chat.get("id")) != get_settings().telegram_owner_chat_id.strip() or chat.get("type") != "private":
        logger.warning("ignored a message from a chat that is not the owner's")
        return
    try:
        reply = await respond(msg["text"])
    except Exception as exc:  # noqa: BLE001 - never leave the owner without an answer
        logger.warning("bot command failed: %s", type(exc).__name__)
        reply = Reply("⚠️ Something went wrong. Try again in a moment.")
    await client.post(f"{base}/sendMessage", json={"chat_id": chat["id"], "text": reply.text[:4000]})
    if reply.delete_incoming:
        with suppress(httpx.HTTPError):
            await client.post(f"{base}/deleteMessage", json={"chat_id": chat["id"], "message_id": msg["message_id"]})


async def run_bot() -> None:
    """Poll Telegram until cancelled. Errors never stop the loop; they only slow it down."""
    token = get_settings().telegram_bot_token.get_secret_value()
    base = f"https://api.telegram.org/bot{token}"
    offset: int | None = None
    delay = 2.0
    async with httpx.AsyncClient(timeout=httpx.Timeout(LONG_POLL_SECONDS + 15.0, connect=10.0)) as client:
        with suppress(httpx.HTTPError):
            await client.post(f"{base}/deleteWebhook")  # getUpdates refuses to work while a webhook is set
        # Skip anything sent while the server was off, so an old command or code is never replayed.
        with suppress(httpx.HTTPError, ValueError, KeyError):
            backlog = (await client.post(f"{base}/getUpdates", json={"offset": -1, "timeout": 0})).json()["result"]
            if backlog:
                offset = backlog[-1]["update_id"] + 1
        logger.info("telegram bot is listening")
        while True:
            try:
                payload: dict[str, Any] = {"timeout": LONG_POLL_SECONDS, "allowed_updates": ["message"]}
                if offset is not None:
                    payload["offset"] = offset
                resp = await client.post(f"{base}/getUpdates", json=payload)
                if resp.status_code == 409:
                    logger.warning("another process is polling this bot token; waiting")
                    await asyncio.sleep(30)
                    continue
                data = resp.json()
                if not data.get("ok"):
                    raise RuntimeError("getUpdates not ok")
                for update_ in data.get("result", []):
                    offset = update_["update_id"] + 1
                    await _handle_update(client, base, update_)
                delay = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the message text may hold the token URL, so log the type only
                logger.warning("telegram poll error: %s", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
