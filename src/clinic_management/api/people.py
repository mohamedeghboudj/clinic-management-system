"""HTTP handlers and route definitions for identity and patient endpoints."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import date

from aiohttp import web

from clinic_management.api.platform import PREFIX, PRINCIPAL, command_context, receipt_json
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.ports.visit import PatientWorkflow
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ValidationError

_REGISTER_FIELDS = frozenset({"given_name", "family_name", "contact", "birth_date"})
_CONTACT_FIELDS = frozenset({"phone", "email"})


def principal_json(principal: Principal) -> dict[str, object]:
    """Serialize a verified Principal into its public JSON representation."""
    return {
        "account_id": str(principal.account_id),
        "clinic_id": str(principal.clinic_id),
        "membership_id": str(principal.membership_id),
        "staff_id": str(principal.staff_id) if principal.staff_id is not None else None,
        "patient_id": str(principal.patient_id) if principal.patient_id is not None else None,
        "roles": sorted(role.value for role in principal.roles),
        "auth_version": principal.auth_version,
    }


def patient_summary_json(summary: PatientSummary) -> dict[str, object]:
    """Serialize a PatientSummary DTO into its wire JSON shape."""
    return {
        "patient_id": str(summary.patient_id),
        "patient_number": summary.patient_number,
        "display_name": summary.display_name,
        "phone": summary.phone,
        "version": summary.version,
    }


def _optional_str(mapping: dict[str, object], key: str) -> str | None:
    """Extract an optional string field, rejecting non-string non-null values."""
    value = mapping.get(key)
    if value is not None and not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key="request.field.invalid")
    return value


def _require_str(mapping: dict[str, object], key: str) -> str:
    """Extract a required string field."""
    value = mapping.get(key)
    if not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key="request.field.invalid")
    return value


def _parse_register_payload(raw: object) -> tuple[str, str, ContactInfo, date | None]:
    """Validate the patient registration request body without accepting unknown fields."""
    if not isinstance(raw, dict) or set(raw) - _REGISTER_FIELDS:
        raise ValidationError(code="INVALID_VALUE", message_key="request.body.invalid")
    given_name = _require_str(raw, "given_name")
    family_name = _require_str(raw, "family_name")

    contact_raw = raw.get("contact")
    if not isinstance(contact_raw, dict) or set(contact_raw) - _CONTACT_FIELDS:
        raise ValidationError(code="INVALID_VALUE", message_key="request.contact.invalid")
    contact = ContactInfo(
        phone=_optional_str(contact_raw, "phone"),
        email=_optional_str(contact_raw, "email"),
    )

    birth_raw = raw.get("birth_date")
    birth_date: date | None = None
    if birth_raw is not None:
        if not isinstance(birth_raw, str):
            raise ValidationError(code="INVALID_VALUE", message_key="request.birth_date.invalid")
        try:
            birth_date = date.fromisoformat(birth_raw)
        except ValueError as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="request.birth_date.invalid"
            ) from exc
    return given_name, family_name, contact, birth_date


def _parse_limit(raw_limit: str | None) -> int:
    """Parse an optional bounded integer page size."""
    if raw_limit is None:
        return 25
    try:
        return int(raw_limit)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="paging.limit.invalid") from exc


@dataclass(frozen=True)
class PatientHTTP:
    """HTTP handlers for /api/v1/me and /api/v1/patients."""

    workflow: PatientWorkflow

    async def me(self, request: web.Request) -> web.Response:
        """Return the server-verified clinic identity for the current session."""
        actor = await asyncio.to_thread(self.workflow.me, request[PRINCIPAL])
        return web.json_response(principal_json(actor), headers={"Cache-Control": "no-store"})

    async def register(self, request: web.Request) -> web.Response:
        """Register a patient atomically under the caller's clinic and command key."""
        ctx = command_context(request)
        try:
            raw: object = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValidationError(code="INVALID_VALUE", message_key="request.body.invalid") from exc
        given_name, family_name, contact, birth_date = _parse_register_payload(raw)
        receipt = await asyncio.to_thread(
            self.workflow.register,
            ctx,
            given_name=given_name,
            family_name=family_name,
            contact=contact,
            birth_date=birth_date,
        )
        return web.json_response(receipt_json(receipt), headers={"Cache-Control": "no-store"})

    async def search(self, request: web.Request) -> web.Response:
        """Search clinic patients with bounded pagination and field masking."""
        query = request.query.get("query", "")
        limit = _parse_limit(request.query.get("limit"))
        cursor = request.query.get("cursor")
        page = PageRequest(limit=limit, cursor=cursor)
        result = await asyncio.to_thread(
            self.workflow.search, request[PRINCIPAL], query=query, page=page
        )
        return web.json_response(
            {
                "items": [patient_summary_json(item) for item in result.items],
                "next_cursor": result.next_cursor,
            },
            headers={"Cache-Control": "no-store"},
        )


def patient_routes(workflow: PatientWorkflow) -> list[web.RouteDef]:
    """Return aiohttp route definitions for M2 identity and patient endpoints."""
    http = PatientHTTP(workflow)
    return [
        web.get(PREFIX + "/me", http.me),
        web.post(PREFIX + "/patients", http.register),
        web.get(PREFIX + "/patients", http.search),
    ]
