"""Unit tests for desktop patient registration, duplicate selection, and search."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.desktop.presenters.patients import (
    PatientFormInput,
    PatientPresenter,
    PatientWorkspaceState,
)
from clinic_management.domain.shared.errors import DependencyUnavailableError, ValidationError
from tests.support.m2_fixtures import FIXED_NOW


async def _exercise_patient_presenter() -> None:
    """Verify validation, duplicate surfacing, registration, pagination, and selection."""
    selected_for_scheduling: list[UUID] = []
    patient_id = uuid4()
    existing_summary = PatientSummary(
        patient_id=patient_id,
        patient_number="PAT-000001",
        display_name="Yasmine Haddad",
        phone="+213555010101",
        version=0,
    )

    client = MagicMock(spec=PatientApiClient)
    client.search = AsyncMock(return_value=Page(items=(existing_summary,), next_cursor="cur-1"))
    new_id = uuid4()
    client.register = AsyncMock(
        return_value=CommandReceipt(
            key=uuid4(),
            operation="PatientWorkflow.register",
            resource_id=new_id,
            resource_version=0,
            committed_at=FIXED_NOW,
        )
    )

    states: list[PatientWorkspaceState] = []
    presenter = PatientPresenter(
        client=client,
        on_state=states.append,
        on_selected=selected_for_scheduling.append,
    )

    bad_state = await presenter.register(PatientFormInput(given_name="", family_name="Haddad"))
    assert bad_state.error_key == "patient.name.required"

    bad_date = await presenter.register(
        PatientFormInput(given_name="Yasmine", family_name="Haddad", birth_date_text="not-a-date")
    )
    assert bad_date.error_key == "patient.birth_date.invalid"

    dup_state = await presenter.register(
        PatientFormInput(given_name="Yasmine", family_name="Haddad", phone="+213555010101")
    )
    assert dup_state.error_key == "patient.duplicate.candidates"
    assert dup_state.duplicate_candidates == (existing_summary,)
    client.register.assert_not_awaited()

    presenter.select_patient(existing_summary.patient_id)
    assert selected_for_scheduling[-1] == existing_summary.patient_id

    reg_state = await presenter.register(
        PatientFormInput(
            given_name="Yasmine",
            family_name="Haddad",
            phone="+213555010101",
            birth_date_text="1992-07-15",
        ),
        confirm_new=True,
    )
    assert reg_state.last_receipt is not None
    assert reg_state.selected_patient_id == new_id
    assert selected_for_scheduling[-1] == new_id

    search_state = await presenter.search("Yas", limit=10)
    assert search_state.items == (existing_summary,)
    assert search_state.next_cursor == "cur-1"

    client.search.side_effect = DependencyUnavailableError(
        code="DEPENDENCY_UNAVAILABLE", message_key="api.busy"
    )
    err_search = await presenter.search("Yas")
    assert err_search.error_key == "api.busy"

    err_reg = await presenter.register(
        PatientFormInput(given_name="Yasmine", family_name="Haddad"),
        confirm_new=False,
    )
    assert err_reg.error_key == "api.busy"

    client.search.side_effect = None
    client.search.return_value = Page(items=(), next_cursor=None)
    auto_reg = await presenter.register(
        PatientFormInput(given_name="NoDup", family_name="Person"),
        confirm_new=False,
    )
    assert auto_reg.last_receipt is not None


async def _exercise_patient_api_client_validation() -> None:
    """Verify PatientApiClient rejects malformed API payloads and passes cursors."""
    visit = MagicMock(spec=VisitClient)
    api = PatientApiClient(visit)

    visit.request = AsyncMock(return_value={"items": "bad"})
    with pytest.raises(ValidationError):
        await api.search("a", page=PageRequest(limit=10, cursor="cur-1"))

    visit.request = AsyncMock(return_value={"items": [], "next_cursor": 123})
    with pytest.raises(ValidationError):
        await api.search("a", page=PageRequest(limit=10))

    visit.request = AsyncMock(return_value={"items": ["bad-item"], "next_cursor": None})
    with pytest.raises(ValidationError):
        await api.search("a", page=PageRequest(limit=10))


def test_desktop_patient_presenter_flows() -> None:
    """Run desktop patient registration, duplicate selection, and search tests."""
    asyncio.run(_exercise_patient_presenter())
    asyncio.run(_exercise_patient_api_client_validation())
