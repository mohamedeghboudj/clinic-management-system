"""Tests for desktop clinical API client and presenter conflict recovery."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

from clinic_management.application.contracts.visit import (
    ChangeHint,
    ConsultationView,
)
from clinic_management.desktop.clients.clinical import ClinicalApiClient, JsonTransport
from clinic_management.desktop.clients.references import ReferenceClient
from clinic_management.desktop.panels._clinical_actions import (
    fetch_patient_lists,
    verify_and_fetch_visit_lists,
)
from clinic_management.desktop.panels._clinical_dispatch import (
    EpochGuardedViewPort,
    _FailureTarget,
    _GuardedPanelTarget,
    apply_panel_state,
    bind_job_origin,
    finalize_matches_snapshot,
    format_job_failure,
    reset_job_origin,
    run_panel_failure,
    should_prompt_before_leave,
)
from clinic_management.desktop.panels._clinical_helpers import SelectionLike
from clinic_management.desktop.panels._clinical_verification import (
    map_visit_verification_error,
    verified_load_consultation,
    verified_start_and_reload,
)
from clinic_management.desktop.presenters.clinical import ClinicalPresenter, ClinicalViewState
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.medication import Medication
from clinic_management.domain.clinical.prescription import PrescriptionItem
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)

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
        self.calls: list[tuple[str, str, object, object, UUID | None, int | None]] = []
        self.note = "Initial note"
        self.status = "DRAFT"
        self.version = 0
        self.fail_next_conflict = False
        self.fail_denied = False
        self.consultation_exists = False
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
        if self.fail_next_conflict and method != "GET":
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
            self.consultation_exists = True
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
        if path.startswith("/appointments/") and path.endswith("/context"):
            return {
                "appointment_id": str(APPT_ID),
                "patient_id": str(PATIENT_ID),
                "status": "CHECKED_IN",
                "consultation_id": str(CONS_ID) if self.consultation_exists else None,
            }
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


def test_clinical_dispatch_guards_and_error_extraction() -> None:
    """Exercise dispatch guards, error formatting, viewport release and failure routing."""
    assert format_job_failure(AuthenticationError(code="A", message_key="a"))[1] == "error"
    assert format_job_failure(PermissionDeniedError(code="P", message_key="p"))[1] == "error"
    assert format_job_failure(NotFoundError(code="N", message_key="n"))[1] == "error"
    assert (
        "TIMEOUT" in format_job_failure("TIMEOUT")[0]
        or "timed out" in format_job_failure("TIMEOUT")[0].lower()
    )
    assert "unavailable" in format_job_failure("DEPENDENCY_UNAVAILABLE")[0].lower()
    assert "unavailable" in format_job_failure(RuntimeError("x"))[0].lower()

    draft = ConsultationView(
        consultation_id=CONS_ID,
        appointment_id=APPT_ID,
        note="saved",
        status=ConsultationStatus.DRAFT,
        version=1,
    )
    clean_state = ClinicalViewState(
        patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation=draft
    )
    sel = cast(
        "SelectionLike",
        SimpleNamespace(
            patient_id=PATIENT_ID,
            appointment_id=APPT_ID,
            consultation_id=None,
            service_ids=(),
            invoice_id=None,
        ),
    )
    assert not should_prompt_before_leave(clean_state, sel, "saved", expired=True)
    assert not should_prompt_before_leave(clean_state, sel, "saved", expired=False)
    dirty_state = ClinicalViewState(
        patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation=draft, dirty=True
    )
    assert not finalize_matches_snapshot(
        dirty_state, (1, 1, CONS_ID, 1, "saved"), epoch=1, visit_token=1, editor_text="saved"
    )

    posts: list[object] = []
    calls: list[tuple[object, bool, object, object]] = []
    expired_flag = [False]
    panel_stub = SimpleNamespace(
        epoch=1,
        visit_token=2,
        closed=False,
        session_expired=False,
        note_edit_seq=0,
        state=clean_state,
        host=SimpleNamespace(
            session=SimpleNamespace(epoch=1),
            jobs=SimpleNamespace(post=lambda cb: posts.append(cb)),
            expire=lambda: None,
        ),
        apply_state=lambda s, expected_epoch, expected_visit, **_k: calls.append(
            ("apply", expected_epoch == 1, expected_visit, s)
        ),
        mark_expired=lambda: (not expired_flag[0], expired_flag.__setitem__(0, True))[0],
        preserve_local_draft=lambda s: replace(s, local_note="preserved", dirty=True),
        sync_panel_view=lambda s, *, clear, reset=None, status=None: calls.append(
            ("sync", clear, reset, status)
        ),
    )
    vp = EpochGuardedViewPort(cast("_GuardedPanelTarget", panel_stub))
    assert vp.is_current()
    vp.render(clean_state)
    tok = bind_job_origin(1, 99)
    try:
        vp.render(clean_state)
    finally:
        reset_job_origin(tok)
    assert len(posts) == 1
    vp.release()
    vp.render(clean_state)
    assert not vp.is_current()

    target = cast("_FailureTarget", panel_stub)
    run_panel_failure(target, "PERMISSION_DENIED", exp_epoch=1, exp_visit=1)
    assert not calls
    run_panel_failure(target, "UNAUTHENTICATED", exp_epoch=1, exp_visit=2)
    run_panel_failure(target, "UNAUTHENTICATED", exp_epoch=1, exp_visit=2)
    run_panel_failure(target, "PERMISSION_DENIED", exp_epoch=1, exp_visit=2)
    apply_panel_state(
        target, ClinicalViewState(error_code="UNAUTHENTICATED"), expected_epoch=1, expected_visit=2
    )
    panel_stub.closed = True
    run_panel_failure(target, "TIMEOUT", exp_epoch=1, exp_visit=2)
    assert any(item[0] == "sync" for item in calls)


def test_visit_verification_edges_headless() -> None:
    """Cover visit-verification helpers, UUID checks and error mappings headlessly."""
    for err_obj, expected_code in (
        (AuthenticationError(code="AUTH_ERR", message_key="auth.x"), "UNAUTHENTICATED"),
        (PermissionDeniedError(code="PERM_ERR", message_key="perm.x"), "PERM_ERR"),
        (DependencyUnavailableError(code="DEP_ERR", message_key="dep.x"), "CONTEXT_UNAVAILABLE"),
        (ValidationError(code="VAL_ERR", message_key="other.err"), "VAL_ERR"),
    ):
        assert map_visit_verification_error(err_obj)[1] == expected_code

    async def run() -> None:
        """Exercise reference validation failures, stale drops and ID mismatches."""
        payload = {"appointment_id": str(UUID(int=0))}
        req = lambda *_a, **_k: asyncio.sleep(0, result=payload)  # noqa: E731
        fb = ReferenceClient(cast("JsonTransport", SimpleNamespace(request=req)))
        try:
            await fb.require_visit(
                patient_id=PATIENT_ID, appointment_id=APPT_ID, consultation_id=None
            )
        except ValidationError as exc:
            assert exc.message_key == "reference.invalid"

        transport = _FakeTransport()
        transport.consultation_exists = True
        client = ClinicalApiClient(transport)
        view_mismatch = await verified_start_and_reload(
            client, patient_id=None, appointment_id=uuid4(), note="Draft", is_current=None
        )
        assert view_mismatch == (None, None, ("clinical.ui.context_mismatch", "CONTEXT_MISMATCH"))
        dropped = await verified_load_consultation(
            client,
            consultation_id=CONS_ID,
            req_patient=PATIENT_ID,
            expected_appointment_id=APPT_ID,
            req_appt=APPT_ID,
            is_current=lambda: False,
        )
        assert dropped == (None, None)
        stale = await verified_load_consultation(
            client,
            consultation_id=CONS_ID,
            req_patient=PATIENT_ID,
            expected_appointment_id=APPT_ID,
            req_appt=uuid4(),
            is_current=lambda: True,
        )
        assert stale == (None, ("clinical.ui.context_mismatch", "CONTEXT_MISMATCH"))

        pr = ClinicalPresenter(client=client, view=_ViewSpy())
        await fetch_patient_lists(pr, None)
        assert len(pr.state.services) == 1
        transport.fail_denied = True
        await fetch_patient_lists(pr, PATIENT_ID)
        await verify_and_fetch_visit_lists(pr, PATIENT_ID, APPT_ID)
        assert pr.state.error_code == "ACCESS_DENIED"
        transport.fail_denied = False
        transport.consultation_exists = False
        await verify_and_fetch_visit_lists(pr, PATIENT_ID, APPT_ID)
        assert len(pr.state.services) == 1

    asyncio.run(run())
