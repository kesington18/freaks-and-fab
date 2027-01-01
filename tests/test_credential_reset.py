"""Database-free tests for the owner credential reset and the bot's conversation (run: pytest -q)."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services import credential_reset as cr
from app.services import telegram_bot as bot

NOW = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
OWNER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean() -> None:
    cr.cancel()


def test_code_flow_pin() -> None:
    code = cr.start(OWNER, cr.Change.PIN, NOW)
    assert len(code) == 6 and code.isdigit()
    assert cr.check_code(code, NOW)[0] is cr.CodeCheck.OK
    assert cr.check_code(code, NOW)[0] is cr.CodeCheck.NONE  # a code works once
    assert cr.set_candidate("4817", NOW) and cr.confirm("4817", NOW)


def test_wrong_codes_lock_the_reset() -> None:
    code = cr.start(OWNER, cr.Change.USERNAME, NOW)
    wrong = "000000" if code != "000000" else "111111"
    results = [cr.check_code(wrong, NOW) for _ in range(cr.MAX_CODE_ATTEMPTS)]
    assert results[0] == (cr.CodeCheck.WRONG, cr.MAX_CODE_ATTEMPTS - 1)
    assert results[-1][0] is cr.CodeCheck.LOCKED
    assert cr.check_code(code, NOW)[0] is cr.CodeCheck.NONE  # the right code no longer works


def test_code_expires() -> None:
    code = cr.start(OWNER, cr.Change.PIN, NOW)
    assert cr.check_code(code, NOW + cr.CODE_TTL + timedelta(seconds=1))[0] is cr.CodeCheck.NONE


def test_confirm_mismatch_goes_back() -> None:
    cr.check_code(cr.start(OWNER, cr.Change.PIN, NOW), NOW)
    cr.set_candidate("4817", NOW)
    assert not cr.confirm("4818", NOW)
    assert cr.current(NOW).stage is cr.Stage.AWAITING_VALUE and cr.current(NOW).candidate is None


def test_a_new_request_replaces_the_old_one() -> None:
    old = cr.start(OWNER, cr.Change.PIN, NOW)
    new = cr.start(OWNER, cr.Change.USERNAME, NOW)
    assert cr.current(NOW).change is cr.Change.USERNAME
    if old != new:
        assert cr.check_code(old, NOW)[0] is cr.CodeCheck.WRONG


class _Applied:
    def __init__(self) -> None:
        self.pins: list[str] = []
        self.names: list[str] = []
        self.taken = False


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> _Applied:
    a = _Applied()

    async def apply_pin(user_id: uuid.UUID, pin: str) -> bool:
        a.pins.append(pin)
        return True

    async def apply_username(user_id: uuid.UUID, username: str) -> str:
        if a.taken:
            return "taken"
        a.names.append(username)
        return "ok"

    async def audit(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(bot, "_apply_pin", apply_pin)
    monkeypatch.setattr(bot, "_apply_username", apply_username)
    monkeypatch.setattr(bot, "_audit", audit)
    return a


def say(text: str) -> bot.Reply:
    return asyncio.run(bot.respond(text))


def test_bot_pin_change_end_to_end(applied: _Applied) -> None:
    code = cr.start(OWNER, cr.Change.PIN, bot.utcnow())
    assert say("12").text.startswith("Send the 6-digit")
    ok = say(code)
    assert "Code accepted" in ok.text and ok.delete_incoming
    assert "too easy" in say("1234").text
    assert "exactly 4 digits" in say("12ab").text
    first = say("4817")
    assert "once more" in first.text and first.delete_incoming
    assert "did not match" in say("4818").text and not applied.pins
    say("4817")
    done = say("4817")
    assert "PIN changed" in done.text and done.delete_incoming and applied.pins == ["4817"]
    assert cr.current(bot.utcnow()) is None  # nothing left open


def test_bot_username_change_and_taken(applied: _Applied) -> None:
    code = cr.start(OWNER, cr.Change.USERNAME, bot.utcnow())
    say(code)
    assert "3-32" in say("A!").text
    assert "once more" in say("Boss.Kesington").text
    applied.taken = True
    assert "already taken" in say("boss.kesington").text
    applied.taken = False
    say("boss.kesington")
    assert "Username changed" in say("boss.kesington").text and applied.names == ["boss.kesington"]


def test_bot_cancel_and_unknown(applied: _Applied) -> None:
    assert say("/cancel").text == "Nothing to cancel."
    cr.start(OWNER, cr.Change.PIN, bot.utcnow())
    assert "Cancelled" in say("/cancel@fab_bot").text
    assert say("/nope").text.startswith("I do not know")
    assert say("random words").text.startswith("Send /help")


def test_transport_answers_only_the_owner_private_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    sent: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        sent.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"ok": True, "result": True})

    class _Settings:
        class telegram_bot_token:  # noqa: N801
            @staticmethod
            def get_secret_value() -> str:
                return "1:abc"

        telegram_owner_chat_id = "42"

    monkeypatch.setattr(bot, "get_settings", lambda: _Settings)

    def update(chat_id: int, text: str, kind: str = "private") -> dict:
        return {"update_id": 1, "message": {"message_id": 7, "text": text, "chat": {"id": chat_id, "type": kind}}}

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            base = "https://api.telegram.org/bot1:abc"
            await bot._handle_update(client, base, update(99, "/help"))  # a stranger
            await bot._handle_update(client, base, update(42, "/help", kind="group"))  # right id, wrong chat type
            assert sent == []
            await bot._handle_update(client, base, update(42, "/help"))
            assert [m for m, _ in sent] == ["sendMessage"] and sent[0][1]["chat_id"] == 42
            sent.clear()
            code = cr.start(OWNER, cr.Change.PIN, bot.utcnow())
            await bot._handle_update(client, base, update(42, code))  # the code message is deleted afterwards
            assert [m for m, _ in sent] == ["sendMessage", "deleteMessage"] and sent[1][1]["message_id"] == 7

    asyncio.run(run())
