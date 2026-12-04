"""Tests for desktop clinical API client, presenter conflict recovery and Tkinter view."""

from __future__ import annotations

import asyncio
import tkinter as tk
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from clinic_management.application.contracts.clinical import ClinicalEntrySummary
from clinic_management.application.contracts.paging import Page
from clinic_management.application.contracts.visit import (
    ChangeHint,
    CommandReceipt,
    ConsultationView,
    EntryHistory,
    ServiceSnapshot,
)
from clinic_management.desktop.clients.clinical import ClinicalApiClient
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.desktop.views.clinical import (
    ClinicalViewFrame,
    format_corrections_text,
    format_prescription_line,
    format_service_line,
)
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.errors import ConflictError, PermissionDeniedError
from clinic_management.domain.shared.money import Money

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000401")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000402")
APPT_ID = UUID("00000000-0000-0000-0000-000000000403")
CONS_ID = UUID("00000000-0000-0000-0000-000000000404")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000405")
ENTRY_ID = UUID("00000000-0000-0000-0000-000000000406")
SVC_ID = UUID("00000000-0000-0000-0000-000000000407")
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)


class _FakeTransport:
    """In-memory scripted JSON transport mimicking PR #54 ``VisitClient.request``."""

    def __init__(self) -> None:
        """Initialize transport call recorder and scripted handlers."""
        self.calls: list[tuple[str, str, Any, Any, UUID | None, int | None]] = []
        self.note = "Initial note"
        self.status = "DRAFT"
        self.version = 0
        self.fail_next_conflict = False
        self.fail_denied = False
        self.amendments: list[dict[str, object]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        key: UUID | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        """Simulate HTTP endpoints and conflict/error behavior."""
        self.calls.append((method, path, body, query, key, version))
        if self.fail_denied:
            raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinical.denied")
        if self.fail_next_conflict:
            self.fail_next_conflict = False
            raise ConflictError(code="STALE_VERSION", message_key="clinical.version_stale")
        if method == "GET":
            return self._handle_get(path)
        return self._handle_write(method, path, body=body, key=key)

    def _handle_write(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None,
        key: UUID | None,
    ) -> dict[str, object]:
        """Handle simulated POST and PATCH write endpoints."""
        if method == "POST" and path == "/consultations":
            assert body is not None
            self.note = str(body["note"])
            return _receipt_dict(key or uuid4(), "ClinicalWorkflow.start", CONS_ID, 0)
        if method == "PATCH" and path.endswith("/note"):
            assert body is not None
            self.note = str(body["note"])
            self.version += 1
            return _receipt_dict(
                key or uuid4(), "ClinicalWorkflow.save_note", CONS_ID, self.version
            )
        if method == "POST" and path.endswith("/finalize"):
            self.status = "FINAL"
            self.version += 1
            return _receipt_dict(key or uuid4(), "ClinicalWorkflow.finalize", CONS_ID, self.version)
        if method == "POST" and path == "/prescriptions":
            return _receipt_dict(key or uuid4(), "ClinicalWorkflow.prescribe", uuid4(), 0)
        if method == "POST" and path.endswith("/amendments"):
            assert body is not None
            aid = uuid4()
            self.amendments.append(
                {
                    "id": str(aid),
                    "clinic_id": str(CLINIC_ID),
                    "patient_id": str(PATIENT_ID),
                    "entry_id": str(ENTRY_ID),
                    "author_id": str(DOCTOR_ID),
                    "reason": str(body["reason"]),
                    "replacement_content": str(body["replacement_content"]),
                    "recorded_at": T0.isoformat(),
                }
            )
            return _receipt_dict(key or uuid4(), "ClinicalWorkflow.amend", aid, 0)
        raise AssertionError(f"Unexpected write {method} {path}")

    def _handle_get(self, path: str) -> dict[str, object]:
        """Handle simulated GET read endpoints."""
        if path.startswith("/consultations/"):
            return {
                "consultation_id": str(CONS_ID),
                "appointment_id": str(APPT_ID),
                "note": self.note,
                "status": self.status,
                "version": self.version,
            }
        if path.endswith("/history"):
            return {
                "items": [
                    {
                        "entry_id": str(ENTRY_ID),
                        "patient_id": str(PATIENT_ID),
                        "kind": "consultation_note",
                        "author_id": str(DOCTOR_ID),
                        "recorded_at": T0.isoformat(),
                        "amended": bool(self.amendments),
                    }
                ],
                "next_cursor": "next-h" if self.amendments else None,
            }
        if path.startswith("/clinical-entries/"):
            return {
                "original": {
                    "id": str(ENTRY_ID),
                    "clinic_id": str(CLINIC_ID),
                    "patient_id": str(PATIENT_ID),
                    "consultation_id": str(CONS_ID),
                    "author_id": str(DOCTOR_ID),
                    "kind": "consultation_note",
                    "content": self.note,
                    "recorded_at": T0.isoformat(),
                },
                "amendments": self.amendments,
            }
        if path == "/services":
            return {
                "items": [
                    {
                        "service_id": str(SVC_ID),
                        "description": "General Consult",
                        "unit_price": {"amount": "1000.00", "currency": "DZD"},
                    }
                ],
                "next_cursor": "next-s",
            }
        raise AssertionError(f"Unexpected GET {path}")


def _receipt_dict(key: UUID, op: str, rid: UUID, ver: int) -> dict[str, object]:
    """Build wire JSON dictionary for ``CommandReceipt``."""
    return {
        "key": str(key),
        "operation": op,
        "resource_id": str(rid),
        "resource_version": ver,
        "committed_at": T0.isoformat(),
    }


class _ViewSpy:
    """Capture rendered ``ClinicalViewState`` snapshots without requiring a GUI."""

    def __init__(self) -> None:
        """Initialize recorded renders list."""
        self.renders: list[ClinicalViewState] = []

    def render(self, state: ClinicalViewState) -> None:
        """Append state update."""
        self.renders.append(state)


def test_desktop_presenter_visit_and_conflict_recovery() -> None:
    """Verify optimistic save, explicit stale recovery and finalization reload."""

    async def run() -> None:
        """Exercise consultation start, draft save, stale conflict and finalize."""
        transport = _FakeTransport()
        client = ClinicalApiClient(transport)
        spy = _ViewSpy()
        presenter = ClinicalPresenter(client=client, view=spy)

        await presenter.save_draft("Ignored")
        await presenter.finalize_current()
        await presenter.issue_prescription()
        await presenter.handle_change_hint(None)

        state = await presenter.start_consultation(
            APPT_ID, "Draft visit note", patient_id=PATIENT_ID
        )
        assert state.note_editable and state.consultation is not None
        state = await presenter.save_draft("Updated note")
        assert state.consultation is not None and state.consultation.version == 1

        transport.fail_next_conflict = True
        state = await presenter.save_draft("Unsaved clinician edits")
        assert state.stale_conflict is True
        assert state.local_note == "Unsaved clinician edits"
        assert state.error_code == "STALE_VERSION"
        assert not state.note_editable

        state = await presenter.load_consultation(CONS_ID)
        assert not state.stale_conflict and state.note_editable
        transport.fail_next_conflict = True
        state = await presenter.finalize_current()
        assert state.stale_conflict is True

        await presenter.load_consultation(CONS_ID)
        state = await presenter.finalize_current()
        assert state.consultation is not None
        assert state.consultation.status is ConsultationStatus.FINAL
        assert not state.note_editable

    asyncio.run(run())


def test_desktop_presenter_prescriptions_sync_and_errors() -> None:
    """Verify ordered prescription edits, amendments, reconnect refetch and error mapping."""

    async def run() -> None:
        """Exercise amendments, prescriptions, cursors, socket hints and error states."""
        transport = _FakeTransport()
        client = ClinicalApiClient(transport)
        presenter = ClinicalPresenter(client=client, view=_ViewSpy())
        await presenter.start_consultation(APPT_ID, "Draft", patient_id=PATIENT_ID)

        state = await presenter.load_entry_corrections(ENTRY_ID)
        assert state.entry_history is not None
        state = await presenter.append_amendment(ENTRY_ID, "Fix", "Amended note")
        assert state.entry_history is not None and len(state.entry_history.amendments) == 1

        item1 = PrescriptionItem(
            medication=Medication(name="Alpha", strength="10 mg"),
            dose="1",
            route="oral",
            frequency="od",
            duration="5d",
        )
        item2 = PrescriptionItem(
            medication=Medication(name="Beta"),
            dose="2",
            route="oral",
            frequency="bd",
            duration="3d",
        )
        presenter.add_prescription_item(item1)
        presenter.add_prescription_item(item2)
        state = presenter.move_prescription_item(1, delta=-1)
        assert [i.medication.name for i in state.prescription_items] == ["Beta", "Alpha"]
        presenter.remove_prescription_item(1)
        state = await presenter.issue_prescription()
        assert state.prescription_items == ()

        assert len((await presenter.load_services()).services) == 1
        assert (await client.list_services(cursor="c1")).next_cursor == "next-s"
        assert (await client.get_history(PATIENT_ID, cursor="h1")).next_cursor == "next-h"
        before = len(transport.calls)
        await presenter.handle_change_hint(None)
        assert len(transport.calls) > before
        await presenter.handle_change_hint(
            ChangeHint(
                event_id=uuid4(),
                event_type="PRESCRIPTION_ISSUED",
                entity_id=CONS_ID,
                entity_version=2,
            )
        )
        await presenter.handle_change_hint(
            ChangeHint(
                event_id=uuid4(),
                event_type="APPOINTMENT_BOOKED",
                entity_id=uuid4(),
                entity_version=1,
            )
        )

        transport.fail_denied = True
        for op in (
            presenter.start_consultation(APPT_ID, "Denied"),
            presenter.load_consultation(CONS_ID),
            presenter.save_draft("Denied"),
            presenter.finalize_current(),
            presenter.issue_prescription(),
            presenter.append_amendment(ENTRY_ID, "Reason", "Denied"),
            presenter.load_patient_history(PATIENT_ID),
            presenter.load_entry_corrections(ENTRY_ID),
            presenter.load_services(),
        ):
            assert (await op).error_code == "ACCESS_DENIED"

    asyncio.run(run())


def test_tkinter_clinical_view_rendering_and_callbacks() -> None:
    """Exercise Tkinter layout widget formatting and state transitions headlessly."""
    item = PrescriptionItem(
        medication=Medication(name="Amoxicillin", strength="500 mg"),
        dose="1 capsule",
        route="oral",
        frequency="tid",
        duration="7d",
    )
    assert "1. Amoxicillin 500 mg" in format_prescription_line(0, item)
    assert format_corrections_text(None) == "No entry selected."
    entry = ClinicalEntry(
        id=ENTRY_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=CONS_ID,
        author_id=DOCTOR_ID,
        kind="consultation_note",
        content="Original text",
        recorded_at=T0,
    )
    amendment = ClinicalAmendment(
        id=uuid4(),
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        entry_id=ENTRY_ID,
        author_id=DOCTOR_ID,
        reason="Correction reason",
        replacement_content="Updated text",
        recorded_at=T0,
    )
    formatted = format_corrections_text(EntryHistory(original=entry, amendments=(amendment,)))
    assert "ORIGINAL [consultation_note]" in formatted and "CORRECTION #1" in formatted
    svc = ServiceSnapshot(
        service_id=SVC_ID,
        description="Consult",
        unit_price=Money(amount=Decimal("1000.00"), currency="DZD"),
    )
    assert format_service_line(svc) == "Consult - 1000.00 DZD"

    recorded: list[tuple[str, object]] = []
    root = tk.Tk()
    root.withdraw()
    try:
        frame = ClinicalViewFrame(
            root,
            on_save_note=lambda text: recorded.append(("save", text)),
            on_finalize=lambda: recorded.append(("finalize", None)),
            on_reload=lambda: recorded.append(("reload", None)),
            on_issue_prescription=lambda: recorded.append(("rx", None)),
            on_amend=lambda r, rep: recorded.append(("amend", (r, rep))),
        )
        frame.render(ClinicalViewState())
        draft_view = ConsultationView(
            consultation_id=CONS_ID,
            appointment_id=APPT_ID,
            note="Draft text",
            status=ConsultationStatus.DRAFT,
            version=0,
        )
        frame.render(
            ClinicalViewState(
                consultation=draft_view,
                local_note="Draft text",
                prescription_items=(item,),
                entry_history=EntryHistory(original=entry, amendments=(amendment,)),
                services=(svc,),
                stale_conflict=False,
            )
        )
        frame.save_btn.invoke()
        frame.finalize_btn.invoke()
        frame.render(
            ClinicalViewState(
                consultation=draft_view,
                local_note="Draft text",
                prescription_items=(item,),
                entry_history=EntryHistory(original=entry, amendments=(amendment,)),
                services=(svc,),
                stale_conflict=True,
                history=Page(
                    items=(
                        ClinicalEntrySummary(
                            entry_id=ENTRY_ID,
                            patient_id=PATIENT_ID,
                            kind="consultation_note",
                            author_id=DOCTOR_ID,
                            recorded_at=T0,
                            amended=True,
                        ),
                    ),
                    next_cursor=None,
                ),
                last_receipt=CommandReceipt(
                    key=uuid4(),
                    operation="ClinicalWorkflow.start",
                    resource_id=CONS_ID,
                    resource_version=0,
                    committed_at=T0,
                ),
            )
        )
        assert "Stale version" in frame.conflict_var.get()
        frame.reload_btn.invoke()
        frame.issue_rx_btn.invoke()
        frame.reason_var.set("Dosage fix")
        frame.replacement_text.insert(0, "Replaced line")
        frame.amend_btn.invoke()
        empty_frame = ClinicalViewFrame(root)
        empty_frame.save_btn.invoke()
        empty_frame.finalize_btn.invoke()
        empty_frame.reload_btn.invoke()
        empty_frame.issue_rx_btn.invoke()
        empty_frame.amend_btn.invoke()
        root.update_idletasks()
        assert len(recorded) == 5
    finally:
        root.destroy()
