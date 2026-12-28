"""Visit-reference verification and shared-contract helpers for ``ClinicalPanel``."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from contextlib import suppress
from importlib import import_module
from importlib.util import find_spec
from typing import Any, Protocol, cast
from uuid import UUID

from clinic_management.application.contracts.visit import CommandReceipt, ConsultationView
from clinic_management.desktop.clients.clinical import ClinicalApiClient, JsonTransport
from clinic_management.domain.scheduling.enums import AppointmentStatus
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)


def collect_widget_nodes(root_widget: object) -> list[object]:
    """Collect descendant widgets before ``destroy`` clears child mappings."""
    stack = [root_widget]
    nodes: list[object] = []
    while stack:
        node = stack.pop()
        nodes.append(node)
        children = getattr(node, "children", None)
        if isinstance(children, dict):
            stack.extend(children.values())
    return nodes


def break_widget_cycles(nodes: list[object], root_widget: object) -> None:
    """Break Tk child/master reference cycles after destroy so Variables collect at once."""
    for node in nodes:
        children = getattr(node, "children", None)
        if isinstance(children, dict):
            children.clear()
        if node is not root_widget and hasattr(node, "master"):
            with suppress(Exception):
                cast("Any", node).master = None


def destroy_panel_widgets(root_widget: tk.Misc) -> None:
    """Collect children, destroy Tk container and break child/master reference cycles."""
    nodes = collect_widget_nodes(root_widget)
    root_widget.destroy()
    break_widget_cycles(nodes, root_widget)


class _ReferenceClientProto(Protocol):
    """Contract matching PR #74 ``desktop.clients.references.ReferenceClient``."""

    def __init__(self, transport: JsonTransport) -> None:
        """Bind authenticated clinic transport."""
        ...

    async def require_visit(
        self,
        *,
        patient_id: UUID,
        appointment_id: UUID,
        consultation_id: UUID | None,
    ) -> None:
        """Verify active visit assignment and encounter linkage via server context."""
        ...


def _valid_nonzero_uuid(raw: object) -> UUID:
    """Parse a required non-zero UUID or raise reference validation failure."""
    try:
        parsed = UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid") from exc
    if parsed.int == 0:
        raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid")
    return parsed


class _FallbackReferenceClient:
    """Temporary fallback matching #74 ``ReferenceClient`` until #74 lands on ``main``."""

    def __init__(self, transport: JsonTransport) -> None:
        """Bind authenticated clinic transport."""
        self.transport = transport

    async def require_visit(
        self,
        *,
        patient_id: UUID,
        appointment_id: UUID,
        consultation_id: UUID | None,
    ) -> None:
        """Verify patient, appointment, status and linked consultation via server API."""
        data = await self.transport.request("GET", f"/appointments/{appointment_id}/context")
        try:
            expected_cons = str(consultation_id) if consultation_id is not None else None
            if (
                _valid_nonzero_uuid(data["appointment_id"]) != appointment_id
                or _valid_nonzero_uuid(data["patient_id"]) != patient_id
                or data["consultation_id"] != expected_cons
                or (
                    consultation_id is None and data["status"] != AppointmentStatus.CHECKED_IN.value
                )
            ):
                raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid")
        except (KeyError, ValueError, TypeError) as exc:
            raise ValidationError(code="INVALID_VALUE", message_key="reference.invalid") from exc


def _reference_client_cls() -> type[_ReferenceClientProto]:
    """Resolve PR #74 ``ReferenceClient`` when merged, else contract-matching fallback."""
    if find_spec("clinic_management.desktop.clients.references") is not None:
        mod = import_module("clinic_management.desktop.clients.references")
        return cast("type[_ReferenceClientProto]", mod.ReferenceClient)
    return _FallbackReferenceClient


async def require_verified_visit(
    transport: JsonTransport,
    *,
    patient_id: UUID,
    appointment_id: UUID,
    consultation_id: UUID | None,
) -> None:
    """Run ``ReferenceClient.require_visit`` inside the active authenticated transport."""
    client = _reference_client_cls()(transport)
    await client.require_visit(
        patient_id=patient_id,
        appointment_id=appointment_id,
        consultation_id=consultation_id,
    )


def map_visit_verification_error(exc: ClinicError) -> tuple[str, str]:
    """Map visit-reference verification failures to safe status key and error code."""
    if isinstance(exc, AuthenticationError):
        return exc.message_key, "UNAUTHENTICATED"
    if isinstance(exc, ValidationError) and exc.message_key == "reference.invalid":
        return "clinical.ui.context_mismatch", "CONTEXT_MISMATCH"
    if isinstance(exc, NotFoundError):
        code = "NOT_FOUND" if exc.code in {None, "", "REQUEST_FAILED"} else exc.code
        return exc.message_key, code
    if isinstance(exc, PermissionDeniedError):
        return exc.message_key, exc.code or "PERMISSION_DENIED"
    if isinstance(exc, DependencyUnavailableError):
        return exc.message_key, "CONTEXT_UNAVAILABLE"
    return exc.message_key, exc.code or "CONTEXT_MISMATCH"


def check_still_current(is_current: Callable[[], bool] | None) -> bool:
    """Return whether captured session, epoch, and selection remain valid."""
    return is_current is None or is_current()


async def verify_visit_step(
    transport: JsonTransport,
    *,
    patient_id: UUID,
    appointment_id: UUID,
    consultation_id: UUID | None,
    is_current: Callable[[], bool] | None,
) -> tuple[bool, tuple[str, str] | None]:
    """Verify visit context via ReferenceClient; return ``(proceed, error_pair)``."""
    try:
        await require_verified_visit(
            transport,
            patient_id=patient_id,
            appointment_id=appointment_id,
            consultation_id=consultation_id,
        )
    except ClinicError as exc:
        return False, map_visit_verification_error(exc)
    return check_still_current(is_current), None


async def verified_start_and_reload(
    client: ClinicalApiClient,
    *,
    patient_id: UUID | None,
    appointment_id: UUID,
    note: str,
    is_current: Callable[[], bool] | None,
) -> tuple[CommandReceipt | None, ConsultationView | None, tuple[str, str] | None]:
    """Verify encounter assignment before start, then reload and verify linkage."""
    if patient_id is not None:
        ok, err = await verify_visit_step(
            client.transport,
            patient_id=patient_id,
            appointment_id=appointment_id,
            consultation_id=None,
            is_current=is_current,
        )
        if not ok:
            return None, None, err
    receipt = await client.start_consultation(appointment_id, note)
    view = await client.get_consultation(receipt.resource_id)
    if view.consultation_id != receipt.resource_id or view.appointment_id != appointment_id:
        return None, None, ("clinical.ui.context_mismatch", "CONTEXT_MISMATCH")
    return receipt, view, None


async def verified_load_consultation(
    client: ClinicalApiClient,
    *,
    consultation_id: UUID,
    req_patient: UUID | None,
    expected_appointment_id: UUID | None,
    req_appt: UUID | None,
    is_current: Callable[[], bool] | None,
) -> tuple[ConsultationView | None, tuple[str, str] | None]:
    """Verify encounter assignment when expected IDs are supplied, then reload view."""
    if expected_appointment_id is not None and req_patient is not None:
        ok, err = await verify_visit_step(
            client.transport,
            patient_id=req_patient,
            appointment_id=expected_appointment_id,
            consultation_id=consultation_id,
            is_current=is_current,
        )
        if not ok:
            return None, err
    view = await client.get_consultation(consultation_id)
    if view.consultation_id != consultation_id or (
        req_appt is not None and view.appointment_id != req_appt
    ):
        return None, ("clinical.ui.context_mismatch", "CONTEXT_MISMATCH")
    return view, None
