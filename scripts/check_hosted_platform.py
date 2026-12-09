"""Check the development service from the same HTTP library as a desktop client."""

import asyncio
import os

from aiohttp import ClientSession, ClientTimeout, WSServerHandshakeError

DEVELOPMENT_API = "https://clinic-management-system-a5zx.onrender.com/api/v1"


async def check(base: str) -> None:
    """Verify dependency readiness and anonymous HTTP and WebSocket denial."""
    async with ClientSession(timeout=ClientTimeout(total=120)) as client:
        async with client.get(base + "/health/ready", allow_redirects=False) as response:
            response.raise_for_status()
            health = await response.json()
            if response.status != 200 or health.get("status") != "OK":
                raise RuntimeError("API dependencies are unavailable")
        async with client.get(base + "/me", allow_redirects=False) as response:
            if response.status != 401 or (await response.json()).get("code") != "UNAUTHENTICATED":
                raise RuntimeError("Unexpected anonymous staff response")
        try:
            async with client.ws_connect(base + "/events"):
                raise RuntimeError("Anonymous event subscription was accepted")
        except WSServerHandshakeError as error:
            if error.status != 401:
                raise
    print("Readiness OK. Anonymous staff HTTP and WebSocket requests both returned 401.")


if __name__ == "__main__":
    asyncio.run(check(os.environ.get("API_BASE_URL", DEVELOPMENT_API).rstrip("/")))
