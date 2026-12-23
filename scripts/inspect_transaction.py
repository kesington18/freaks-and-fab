"""Dump the real Monnify search + status JSON for the newest transaction.   python -m scripts.inspect_transaction"""

import asyncio
import json
from urllib.parse import quote

import httpx

from app.config import get_settings


async def main() -> None:
    s = get_settings()
    auth = httpx.BasicAuth(s.moniepoint_api_key.get_secret_value(), s.moniepoint_secret_key.get_secret_value())
    async with httpx.AsyncClient(base_url=s.moniepoint_base_url, timeout=30) as c:
        token = (await c.post(s.moniepoint_auth_path, auth=auth)).json()["responseBody"]["accessToken"]
        h = {"Authorization": f"Bearer {token}"}
        r = await c.get(s.moniepoint_query_path, params={"page": 0, "size": 1}, headers=h)
        body = r.json()
        items = body.get("responseBody", {}).get("content", [])
        print("SEARCH", r.status_code, json.dumps(items[:1], indent=2))
        if items:
            ref = items[0]["transactionReference"]
            r2 = await c.get(s.moniepoint_transaction_path.format(reference=quote(ref, safe="")), headers=h)
            print("STATUS", r2.status_code, json.dumps(r2.json().get("responseBody"), indent=2))


asyncio.run(main())