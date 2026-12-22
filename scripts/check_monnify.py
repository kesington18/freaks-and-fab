"""Connectivity check against Monnify (prints no secrets).   python -m scripts.check_monnify"""

import asyncio

import httpx

from app.config import get_settings


async def main() -> None:
    s = get_settings()
    key = s.moniepoint_api_key.get_secret_value()
    secret = s.moniepoint_secret_key.get_secret_value()
    async with httpx.AsyncClient(base_url=s.moniepoint_base_url, timeout=15) as c:
        r = await c.post(s.moniepoint_auth_path, auth=httpx.BasicAuth(key, secret))
        print("auth:", r.status_code, r.json().get("responseMessage"))
        token = r.json()["responseBody"]["accessToken"]
        r2 = await c.get(
            s.moniepoint_query_path,
            params={"page": 0, "size": 5},
            headers={"Authorization": f"Bearer {token}"},
        )
        print("search:", r2.status_code, str(r2.json())[:300])


asyncio.run(main())
