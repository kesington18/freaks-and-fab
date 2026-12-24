"""Find your Telegram chat id.   Send any message to your bot first, then:
    set TELEGRAM_BOT_TOKEN=123:abc & python -m scripts.telegram_chat_id
Prints chat ids only (never the token)."""

import os

import httpx

token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
if not token:
    raise SystemExit("Set TELEGRAM_BOT_TOKEN first.")
data = httpx.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15).json()
seen: dict[int, str] = {}
for update in data.get("result", []):
    chat = (update.get("message") or update.get("my_chat_member") or {}).get("chat", {})
    if "id" in chat:
        seen[chat["id"]] = chat.get("first_name") or chat.get("title") or ""
if not seen:
    print("No chats yet: open your bot in Telegram, press Start, send 'hi', then run this again.")
for chat_id, name in seen.items():
    print(f"chat id {chat_id}  ({name})")
