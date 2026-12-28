"""Authenticated read endpoints shared by the clinical and billing workspaces."""

import asyncio
from typing import Protocol
from uuid import UUID

from aiohttp import web

from clinic_management.api.platform import PREFIX, PRINCIPAL
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ValidationError


class ReferenceReader(Protocol):
    """Require verified staff identity separately from every untrusted identifier."""

    def appointment(self, actor: Principal, appointment_id: UUID) -> dict[str, object]:
        """Return the current assigned encounter references."""
        ...

    def billable(self, actor: Principal, consultation_id: UUID) -> dict[str, object]:
        """Return only IDs needed to bill an authorized finalized consultation."""
        ...

    def payments(self, actor: Principal, invoice_id: UUID, after: UUID | None) -> dict[str, object]:
        """Return a bounded page of payments on one visible invoice."""
        ...


def _identifier(value: str) -> UUID:
    """Reject invalid path and cursor values without reflecting their contents."""
    try:
        result = UUID(value)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid") from exc
    if not result.int:
        raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid")
    return result


def _private(payload: dict[str, object]) -> web.Response:
    """Prevent storage of staff-only references by clients and intermediaries."""
    return web.json_response(payload, headers={"Cache-Control": "no-store"})


def reference_routes(reader: ReferenceReader) -> tuple[web.RouteDef, ...]:
    """Mount the projections behind the platform authentication middleware."""

    async def appointment(request: web.Request) -> web.Response:
        """Resolve the encounter for the treating staff member."""
        key = _identifier(request.match_info["appointment_id"])
        return _private(await asyncio.to_thread(reader.appointment, request[PRINCIPAL], key))

    async def billable(request: web.Request) -> web.Response:
        """Resolve billing context without exposing clinical history."""
        key = _identifier(request.match_info["consultation_id"])
        return _private(await asyncio.to_thread(reader.billable, request[PRINCIPAL], key))

    async def payments(request: web.Request) -> web.Response:
        """Return matching payment references without any command retry keys."""
        key = _identifier(request.match_info["invoice_id"])
        after = _identifier(request.query["after"]) if "after" in request.query else None
        return _private(await asyncio.to_thread(reader.payments, request[PRINCIPAL], key, after))

    return (
        web.get(PREFIX + "/appointments/{appointment_id}/context", appointment),
        web.get(PREFIX + "/consultations/{consultation_id}/billing-context", billable),
        web.get(PREFIX + "/invoices/{invoice_id}/payments", payments),
    )
