"""Dump the real Monnify search + status JSON for the newest transaction.   python -m scripts.inspect_transaction

Credentials are never printed: any field whose name ends in "token" (e.g. cardDetails.cardToken) is
replaced with [REDACTED] before output, so the dump is safe to paste into a chat or ticket.
"""

import asyncio
import json
from typing import Any
from urllib.parse import quote

import httpx

from app.config import get_settings

REDACTED = "[REDACTED]"


def redact_sensitive(value: Any) -> Any:
    """Return a copy of a JSON-like value with every `*token` field masked, at any depth."""
    if isinstance(value, dict):
        return {
            key: REDACTED if isinstance(key, str) and key.lower().endswith("token") else redact_sensitive(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    return value


async def main() -> None:
    s = get_settings()
    auth = httpx.BasicAuth(s.moniepoint_api_key.get_secret_value(), s.moniepoint_secret_key.get_secret_value())
    async with httpx.AsyncClient(base_url=s.moniepoint_base_url, timeout=30) as c:
        token = (await c.post(s.moniepoint_auth_path, auth=auth)).json()["responseBody"]["accessToken"]
        h = {"Authorization": f"Bearer {token}"}
        r = await c.get(s.moniepoint_query_path, params={"page": 0, "size": 1}, headers=h)
        body = r.json()
        items = body.get("responseBody", {}).get("content", [])
        print("SEARCH", r.status_code, json.dumps(redact_sensitive(items[:1]), indent=2))
        if items:
            ref = items[0]["transactionReference"]
            r2 = await c.get(s.moniepoint_transaction_path.format(reference=quote(ref, safe="")), headers=h)
            print("STATUS", r2.status_code, json.dumps(redact_sensitive(r2.json().get("responseBody")), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
