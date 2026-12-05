"""HTTP handlers and aiohttp route definitions for scheduling endpoints."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib import import_module
from typing import Protocol, cast
from uuid import UUID, uuid4

from clinic_management.api.scheduling_schemas import (
    decode_book_payload,
    decode_cancel_payload,
    decode_reschedule_payload,
    encode_appointment_summary,
    encode_booking_resource,
    encode_page,
    encode_receipt,
    parse_command_headers,
    parse_if_match,
    parse_resources_query,
    parse_schedule_query,
    parse_uuid,
)
from clinic_management.application.ports.visit import BookingWorkflow
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ValidationError

PREFIX = "/api/v1"


class HttpRequest(Protocol):
    """Framework-neutral request interface implemented by aiohttp and test requests."""

    @property
    def headers(self) -> Mapping[str, str]:
        """Return request headers."""
        ...

    @property
    def match_info(self) -> Mapping[str, str]:
        """Return matched URL path parameters."""
        ...

    @property
    def query(self) -> Mapping[str, str]:
        """Return parsed query parameters."""
        ...

    async def text(self) -> str:
        """Read the raw UTF-8 request body."""
        ...


type RouteWrapper = Callable[
    [Callable[[HttpRequest, Principal, UUID], Awaitable[dict[str, object]]]],
    Callable[[object], Awaitable[object]],
]


async def _json_body(request: HttpRequest) -> object:
    """Parse a JSON request body, raising ``ValidationError`` on invalid JSON."""
    raw = await request.text()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="request.json.invalid") from exc


@dataclass(frozen=True)
class SchedulingHTTP:
    """HTTP adapter mapping connected-visit scheduling routes to ``BookingWorkflow``."""

    workflow: BookingWorkflow

    async def book(
        self, request: HttpRequest, principal: Principal, correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``POST /api/v1/appointments``."""
        corr = uuid4() if correlation_id is None else correlation_id
        ctx = parse_command_headers(request.headers, principal=principal, correlation_id=corr)
        patient_id, doctor_id, room_id, slot = decode_book_payload(await _json_body(request))
        receipt = await asyncio.to_thread(
            self.workflow.book,
            ctx,
            patient_id=patient_id,
            doctor_id=doctor_id,
            room_id=room_id,
            slot=slot,
        )
        return encode_receipt(receipt)

    async def check_in(
        self, request: HttpRequest, principal: Principal, correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``POST /api/v1/appointments/{appointment_id}/check-in``."""
        corr = uuid4() if correlation_id is None else correlation_id
        ctx = parse_command_headers(request.headers, principal=principal, correlation_id=corr)
        expected_version = parse_if_match(request.headers)
        appointment_id = parse_uuid(
            request.match_info.get("appointment_id"), field="appointment_id"
        )
        receipt = await asyncio.to_thread(
            self.workflow.check_in,
            ctx,
            appointment_id=appointment_id,
            expected_version=expected_version,
        )
        return encode_receipt(receipt)

    async def schedule(
        self, request: HttpRequest, principal: Principal, _correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``GET /api/v1/appointments``."""
        doctor_id, day, page = parse_schedule_query(request.query)
        result = await asyncio.to_thread(
            self.workflow.schedule, principal, doctor_id=doctor_id, day=day, page=page
        )
        return encode_page(result, encode_appointment_summary)

    async def cancel(
        self, request: HttpRequest, principal: Principal, correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``POST /api/v1/appointments/{appointment_id}/cancel``."""
        corr = uuid4() if correlation_id is None else correlation_id
        ctx = parse_command_headers(request.headers, principal=principal, correlation_id=corr)
        expected_version = parse_if_match(request.headers)
        appointment_id = parse_uuid(
            request.match_info.get("appointment_id"), field="appointment_id"
        )
        reason = decode_cancel_payload(await _json_body(request))
        receipt = await asyncio.to_thread(
            self.workflow.cancel,
            ctx,
            appointment_id=appointment_id,
            reason=reason,
            expected_version=expected_version,
        )
        return encode_receipt(receipt)

    async def reschedule(
        self, request: HttpRequest, principal: Principal, correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``POST /api/v1/appointments/{appointment_id}/reschedule``."""
        corr = uuid4() if correlation_id is None else correlation_id
        ctx = parse_command_headers(request.headers, principal=principal, correlation_id=corr)
        expected_version = parse_if_match(request.headers)
        appointment_id = parse_uuid(
            request.match_info.get("appointment_id"), field="appointment_id"
        )
        slot = decode_reschedule_payload(await _json_body(request))
        receipt = await asyncio.to_thread(
            self.workflow.reschedule,
            ctx,
            appointment_id=appointment_id,
            slot=slot,
            expected_version=expected_version,
        )
        return encode_receipt(receipt)

    async def complete(
        self, request: HttpRequest, principal: Principal, correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``POST /api/v1/appointments/{appointment_id}/complete``."""
        corr = uuid4() if correlation_id is None else correlation_id
        ctx = parse_command_headers(request.headers, principal=principal, correlation_id=corr)
        expected_version = parse_if_match(request.headers)
        appointment_id = parse_uuid(
            request.match_info.get("appointment_id"), field="appointment_id"
        )
        receipt = await asyncio.to_thread(
            self.workflow.complete,
            ctx,
            appointment_id=appointment_id,
            expected_version=expected_version,
        )
        return encode_receipt(receipt)

    async def resources(
        self, request: HttpRequest, principal: Principal, _correlation_id: UUID | None = None
    ) -> dict[str, object]:
        """Handle ``GET /api/v1/booking-resources``."""
        kind, page = parse_resources_query(request.query)
        result = await asyncio.to_thread(self.workflow.resources, principal, kind=kind, page=page)
        return encode_page(result, encode_booking_resource)


def scheduling_routes(http: SchedulingHTTP, wrap: RouteWrapper) -> tuple[object, ...]:
    """Build aiohttp ``RouteDef`` entries for the shared ``FeatureAdapters`` bundle.

    Args:
        http: Configured ``SchedulingHTTP`` handler collection.
        wrap: Platform wrapper resolving ``Principal``, ``correlation_id`` and JSON response.

    Returns:
        Tuple of ``aiohttp.web.RouteDef`` definitions under ``/api/v1``.
    """
    web = import_module("aiohttp.web")
    route_defs = (
        ("POST", PREFIX + "/appointments", http.book),
        ("GET", PREFIX + "/appointments", http.schedule),
        ("POST", PREFIX + "/appointments/{appointment_id}/check-in", http.check_in),
        ("POST", PREFIX + "/appointments/{appointment_id}/cancel", http.cancel),
        ("POST", PREFIX + "/appointments/{appointment_id}/reschedule", http.reschedule),
        ("POST", PREFIX + "/appointments/{appointment_id}/complete", http.complete),
        ("GET", PREFIX + "/booking-resources", http.resources),
    )
    return tuple(
        cast("object", web.route(method, path, wrap(handler)))
        for method, path, handler in route_defs
    )
