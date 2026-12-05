"""HTTP handlers and aiohttp route definitions for connected clinical care."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib import import_module
from typing import Protocol, cast
from uuid import UUID

from clinic_management.api.clinical_schemas import (
    decode_amend_payload,
    decode_note_payload,
    decode_prescribe_payload,
    decode_start_payload,
    encode_consultation_view,
    encode_entry_history,
    encode_entry_summary,
    encode_page,
    encode_receipt,
    encode_service_snapshot,
    parse_command_context_headers,
    parse_expected_version_header,
    parse_page_query,
    parse_uuid,
)
from clinic_management.application.ports.visit import ClinicalWorkflow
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
        """Return URL query string parameters."""
        ...

    async def text(self) -> str:
        """Read UTF-8 request body text."""
        ...


class _KeyedRequest(HttpRequest, Protocol):
    """Request carrying aiohttp-style typed RequestKey lookups."""

    def __getitem__(self, key: object) -> object:
        """Read request-scoped dependency."""
        ...


class _WebModule(Protocol):
    """Subset of aiohttp.web consumed at integration runtime."""

    def json_response(
        self,
        data: object,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> object:
        """Encode JSON response."""
        ...

    def get(self, path: str, handler: Callable[[_KeyedRequest], Awaitable[object]]) -> object:
        """Create GET route definition."""
        ...

    def post(self, path: str, handler: Callable[[_KeyedRequest], Awaitable[object]]) -> object:
        """Create POST route definition."""
        ...

    def patch(self, path: str, handler: Callable[[_KeyedRequest], Awaitable[object]]) -> object:
        """Create PATCH route definition."""
        ...


class _PlatformModule(Protocol):
    """Platform keys exported by ``clinic_management.api.platform``."""

    PRINCIPAL: object
    CORRELATION: object


@dataclass(frozen=True, kw_only=True)
class JsonResult:
    """Framework-neutral JSON response payload returned by HTTP handlers."""

    status: int
    body: dict[str, object]


async def read_json_object(request: HttpRequest) -> object:
    """Parse JSON body strictly, mapping malformed JSON syntax to ``ValidationError``."""
    raw = await request.text()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="request.json.invalid") from exc


async def read_optional_empty_body(request: HttpRequest) -> None:
    """Verify body-less mutation endpoints carry no unexpected fields."""
    raw = (await request.text()).strip()
    if not raw:
        return
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="request.json.invalid") from exc
    if parsed != {}:
        raise ValidationError(code="INVALID_VALUE", message_key="request.fields.unknown")


class ClinicalHttpHandlers:
    """Connect the nine connected-visit clinical routes to ``ClinicalWorkflow``."""

    def __init__(self, workflow: ClinicalWorkflow) -> None:
        """Bind handlers to a server-side ``ClinicalWorkflow`` instance."""
        self.workflow = workflow

    async def start(
        self,
        request: HttpRequest,
        *,
        principal: Principal,
        correlation_id: UUID,
    ) -> JsonResult:
        """Handle ``POST /api/v1/consultations``."""
        ctx = parse_command_context_headers(principal, request.headers, correlation_id)
        appointment_id, note = decode_start_payload(await read_json_object(request))
        receipt = await asyncio.to_thread(
            self.workflow.start, ctx, appointment_id=appointment_id, note=note
        )
        return JsonResult(status=200, body=encode_receipt(receipt))

    async def save_note(
        self,
        request: HttpRequest,
        *,
        principal: Principal,
        correlation_id: UUID,
    ) -> JsonResult:
        """Handle ``PATCH /api/v1/consultations/{consultation_id}/note``."""
        ctx = parse_command_context_headers(principal, request.headers, correlation_id)
        version = parse_expected_version_header(request.headers)
        consultation_id = parse_uuid(
            request.match_info.get("consultation_id"),
            message_key="clinical.consultation.id.invalid",
        )
        note = decode_note_payload(await read_json_object(request))
        receipt = await asyncio.to_thread(
            self.workflow.save_note,
            ctx,
            consultation_id=consultation_id,
            note=note,
            expected_version=version,
        )
        return JsonResult(status=200, body=encode_receipt(receipt))

    async def finalize(
        self,
        request: HttpRequest,
        *,
        principal: Principal,
        correlation_id: UUID,
    ) -> JsonResult:
        """Handle ``POST /api/v1/consultations/{consultation_id}/finalize``."""
        ctx = parse_command_context_headers(principal, request.headers, correlation_id)
        version = parse_expected_version_header(request.headers)
        consultation_id = parse_uuid(
            request.match_info.get("consultation_id"),
            message_key="clinical.consultation.id.invalid",
        )
        await read_optional_empty_body(request)
        receipt = await asyncio.to_thread(
            self.workflow.finalize,
            ctx,
            consultation_id=consultation_id,
            expected_version=version,
        )
        return JsonResult(status=200, body=encode_receipt(receipt))

    async def amend(
        self,
        request: HttpRequest,
        *,
        principal: Principal,
        correlation_id: UUID,
    ) -> JsonResult:
        """Handle ``POST /api/v1/clinical-entries/{entry_id}/amendments``."""
        ctx = parse_command_context_headers(principal, request.headers, correlation_id)
        entry_id = parse_uuid(
            request.match_info.get("entry_id"),
            message_key="clinical.entry.id.invalid",
        )
        reason, replacement = decode_amend_payload(await read_json_object(request))
        receipt = await asyncio.to_thread(
            self.workflow.amend,
            ctx,
            entry_id=entry_id,
            reason=reason,
            replacement_content=replacement,
        )
        return JsonResult(status=200, body=encode_receipt(receipt))

    async def prescribe(
        self,
        request: HttpRequest,
        *,
        principal: Principal,
        correlation_id: UUID,
    ) -> JsonResult:
        """Handle ``POST /api/v1/prescriptions``."""
        ctx = parse_command_context_headers(principal, request.headers, correlation_id)
        consultation_id, items = decode_prescribe_payload(await read_json_object(request))
        receipt = await asyncio.to_thread(
            self.workflow.prescribe,
            ctx,
            consultation_id=consultation_id,
            items=items,
        )
        return JsonResult(status=200, body=encode_receipt(receipt))

    async def history(self, request: HttpRequest, *, principal: Principal) -> JsonResult:
        """Handle ``GET /api/v1/patients/{patient_id}/history``."""
        patient_id = parse_uuid(
            request.match_info.get("patient_id"),
            message_key="patient.id.invalid",
        )
        page_req = parse_page_query(request.query)
        page = await asyncio.to_thread(
            self.workflow.history, principal, patient_id=patient_id, page=page_req
        )
        return JsonResult(
            status=200,
            body=encode_page([encode_entry_summary(item) for item in page.items], page),
        )

    async def services(self, request: HttpRequest, *, principal: Principal) -> JsonResult:
        """Handle ``GET /api/v1/services``."""
        page_req = parse_page_query(request.query)
        page = await asyncio.to_thread(self.workflow.services, principal, page=page_req)
        return JsonResult(
            status=200,
            body=encode_page([encode_service_snapshot(item) for item in page.items], page),
        )

    async def consultation(self, request: HttpRequest, *, principal: Principal) -> JsonResult:
        """Handle ``GET /api/v1/consultations/{consultation_id}``."""
        consultation_id = parse_uuid(
            request.match_info.get("consultation_id"),
            message_key="clinical.consultation.id.invalid",
        )
        view = await asyncio.to_thread(
            self.workflow.consultation, principal, consultation_id=consultation_id
        )
        return JsonResult(status=200, body=encode_consultation_view(view))

    async def corrections(self, request: HttpRequest, *, principal: Principal) -> JsonResult:
        """Handle ``GET /api/v1/clinical-entries/{entry_id}``."""
        entry_id = parse_uuid(
            request.match_info.get("entry_id"),
            message_key="clinical.entry.id.invalid",
        )
        history = await asyncio.to_thread(self.workflow.corrections, principal, entry_id=entry_id)
        return JsonResult(status=200, body=encode_entry_history(history))


def _wrap_command(
    fn: Callable[..., Awaitable[JsonResult]],
    web_mod: _WebModule,
    principal_key: object,
    correlation_key: object,
) -> Callable[[_KeyedRequest], Awaitable[object]]:
    """Adapt a clinical write handler to an aiohttp ``Request`` handler."""

    async def handle(request: _KeyedRequest) -> object:
        """Execute command handler with server-verified principal and correlation ID."""
        result = await fn(
            request,
            principal=cast("Principal", request[principal_key]),
            correlation_id=cast("UUID", request[correlation_key]),
        )
        return web_mod.json_response(result.body, status=result.status)

    return handle


def _wrap_query(
    fn: Callable[..., Awaitable[JsonResult]],
    web_mod: _WebModule,
    principal_key: object,
) -> Callable[[_KeyedRequest], Awaitable[object]]:
    """Adapt a clinical read handler to an aiohttp ``Request`` handler."""

    async def handle(request: _KeyedRequest) -> object:
        """Execute read handler with server-verified principal."""
        result = await fn(request, principal=cast("Principal", request[principal_key]))
        return web_mod.json_response(
            result.body,
            status=result.status,
            headers={"Cache-Control": "no-store"},
        )

    return handle


def clinical_aiohttp_routes(workflow: ClinicalWorkflow) -> list[object]:
    """Build aiohttp ``RouteDef`` entries matching ``PlatformHTTP`` and ``FeatureAdapters``."""
    web_mod = cast("_WebModule", cast("object", import_module("aiohttp.web")))
    platform_mod = cast(
        "_PlatformModule",
        cast("object", import_module("clinic_management.api.platform")),
    )
    principal_key = platform_mod.PRINCIPAL
    correlation_key = platform_mod.CORRELATION
    handlers = ClinicalHttpHandlers(workflow)
    return [
        web_mod.post(
            PREFIX + "/consultations",
            _wrap_command(handlers.start, web_mod, principal_key, correlation_key),
        ),
        web_mod.patch(
            PREFIX + "/consultations/{consultation_id}/note",
            _wrap_command(handlers.save_note, web_mod, principal_key, correlation_key),
        ),
        web_mod.post(
            PREFIX + "/consultations/{consultation_id}/finalize",
            _wrap_command(handlers.finalize, web_mod, principal_key, correlation_key),
        ),
        web_mod.post(
            PREFIX + "/clinical-entries/{entry_id}/amendments",
            _wrap_command(handlers.amend, web_mod, principal_key, correlation_key),
        ),
        web_mod.post(
            PREFIX + "/prescriptions",
            _wrap_command(handlers.prescribe, web_mod, principal_key, correlation_key),
        ),
        web_mod.get(
            PREFIX + "/patients/{patient_id}/history",
            _wrap_query(handlers.history, web_mod, principal_key),
        ),
        web_mod.get(
            PREFIX + "/services",
            _wrap_query(handlers.services, web_mod, principal_key),
        ),
        web_mod.get(
            PREFIX + "/consultations/{consultation_id}",
            _wrap_query(handlers.consultation, web_mod, principal_key),
        ),
        web_mod.get(
            PREFIX + "/clinical-entries/{entry_id}",
            _wrap_query(handlers.corrections, web_mod, principal_key),
        ),
    ]
