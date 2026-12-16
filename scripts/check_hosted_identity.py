"""Opt-in hosted identity acceptance check for an invited synthetic staff account."""

import asyncio
from getpass import getpass
from uuid import UUID, uuid4

from aiohttp import ClientSession, ClientTimeout

from clinic_management.domain.access.enums import Role
from scripts.check_hosted_platform import DEVELOPMENT_API, check


async def verify_staff(clinic: UUID, role: Role, token: str) -> None:
    """Verify the selected clinic and role, then deny a different clinic on the same token."""
    if not token.strip():
        raise ValueError("Supply a current synthetic staff access token.")
    headers = {"Authorization": f"Bearer {token}", "X-Clinic-ID": str(clinic)}
    async with ClientSession(timeout=ClientTimeout(total=30)) as client:
        endpoint = DEVELOPMENT_API + "/me"
        async with client.get(endpoint, headers=headers, allow_redirects=False) as response:
            if response.status != 200 or "no-store" not in response.headers.get(
                "Cache-Control", ""
            ):
                raise RuntimeError(
                    f"Staff identity or cache policy check failed ({response.status})"
                )
            identity = await response.json()
            if identity.get("clinic_id") != str(clinic) or role.value not in identity.get(
                "roles", []
            ):
                raise RuntimeError("Unexpected clinic or role")
        headers["X-Clinic-ID"] = str(uuid4())
        async with client.get(endpoint, headers=headers, allow_redirects=False) as denied:
            if denied.status != 403:
                raise RuntimeError(f"Expected clinic denial, received {denied.status}")
    print("Staff identity, role and no-store verified. Other clinic denied.")


def main() -> None:
    """Check the fixed development service without persisting or printing credentials."""
    asyncio.run(check(DEVELOPMENT_API))
    clinic = UUID(input("Synthetic clinic UUID: ").strip())
    role = Role(input("Expected role (e.g. SECRETARY): ").strip().upper())
    asyncio.run(verify_staff(clinic, role, getpass("Synthetic staff access token: ").strip()))


if __name__ == "__main__":
    main()
