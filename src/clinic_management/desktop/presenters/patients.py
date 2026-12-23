"""Desktop presenter for patient registration, duplicate review, search, and selection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.people import PatientSummary
from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.desktop.clients.patients import PatientApiClient
from clinic_management.domain.shared.contact import ContactInfo
from clinic_management.domain.shared.errors import ClinicError, ValidationError


@dataclass(frozen=True, kw_only=True)
class PatientFormInput:
    """User-entered patient registration fields before API submission."""

    given_name: str
    family_name: str
    phone: str | None = None
    email: str | None = None
    birth_date_text: str | None = None


@dataclass(frozen=True, kw_only=True)
class PatientWorkspaceState:
    """UI-bindable state for patient search, duplicate selection, and registration."""

    items: tuple[PatientSummary, ...] = ()
    next_cursor: str | None = None
    selected_patient_id: UUID | None = None
    duplicate_candidates: tuple[PatientSummary, ...] = ()
    last_receipt: CommandReceipt | None = None
    busy: bool = False
    error_key: str | None = None


def _validate_form(form: PatientFormInput) -> tuple[str, str, ContactInfo, date | None]:
    """Validate patient form inputs locally before sending an API command."""
    given = form.given_name.strip()
    family = form.family_name.strip()
    if not given or not family:
        raise ValidationError(code="INVALID_VALUE", message_key="patient.name.required")
    contact = ContactInfo(
        phone=form.phone.strip() if form.phone and form.phone.strip() else None,
        email=form.email.strip() if form.email and form.email.strip() else None,
    )
    birth_date: date | None = None
    if form.birth_date_text and form.birth_date_text.strip():
        try:
            birth_date = date.fromisoformat(form.birth_date_text.strip())
        except ValueError as exc:
            raise ValidationError(
                code="INVALID_VALUE", message_key="patient.birth_date.invalid"
            ) from exc
    return given, family, contact, birth_date


class PatientPresenter:
    """Coordinate patient registration, duplicate selection, search, and scheduling handoff."""

    def __init__(
        self,
        *,
        client: PatientApiClient,
        on_state: Callable[[PatientWorkspaceState], None] | None = None,
        on_selected: Callable[[UUID], None] | None = None,
    ) -> None:
        """Initialize the presenter with the patient API client and callbacks."""
        self.client = client
        self.on_state = on_state
        self.on_selected = on_selected
        self.state = PatientWorkspaceState()

    def _emit(self, state: PatientWorkspaceState) -> PatientWorkspaceState:
        """Store and publish updated workspace state."""
        self.state = state
        if self.on_state is not None:
            self.on_state(state)
        return state

    async def search(
        self, query: str, *, limit: int = 25, cursor: str | None = None
    ) -> PatientWorkspaceState:
        """Search clinic patients using bounded pagination."""
        self._emit(
            PatientWorkspaceState(
                items=self.state.items,
                next_cursor=self.state.next_cursor,
                selected_patient_id=self.state.selected_patient_id,
                busy=True,
            )
        )
        try:
            page = await self.client.search(query, page=PageRequest(limit=limit, cursor=cursor))
        except ClinicError as exc:
            return self._emit(
                PatientWorkspaceState(
                    items=self.state.items,
                    next_cursor=self.state.next_cursor,
                    selected_patient_id=self.state.selected_patient_id,
                    error_key=exc.message_key,
                )
            )
        return self._emit(
            PatientWorkspaceState(
                items=page.items,
                next_cursor=page.next_cursor,
                selected_patient_id=self.state.selected_patient_id,
            )
        )

    async def register(
        self,
        form: PatientFormInput,
        *,
        key: UUID | None = None,
        confirm_new: bool = False,
    ) -> PatientWorkspaceState:
        """Validate, surface potential duplicates for manual selection, or register."""
        try:
            given, family, contact, birth_date = _validate_form(form)
        except ValidationError as exc:
            return self._emit(
                PatientWorkspaceState(
                    items=self.state.items,
                    next_cursor=self.state.next_cursor,
                    selected_patient_id=self.state.selected_patient_id,
                    error_key=exc.message_key,
                )
            )

        self._emit(
            PatientWorkspaceState(
                items=self.state.items,
                next_cursor=self.state.next_cursor,
                selected_patient_id=self.state.selected_patient_id,
                busy=True,
            )
        )
        try:
            if not confirm_new:
                existing = await self.client.search(f"{given} {family}", page=PageRequest(limit=5))
                if existing.items:
                    return self._emit(
                        PatientWorkspaceState(
                            items=self.state.items,
                            next_cursor=self.state.next_cursor,
                            selected_patient_id=self.state.selected_patient_id,
                            duplicate_candidates=existing.items,
                            error_key="patient.duplicate.candidates",
                        )
                    )
            receipt = await self.client.register(
                given_name=given,
                family_name=family,
                contact=contact,
                birth_date=birth_date,
                key=key or uuid4(),
            )
        except ClinicError as exc:
            return self._emit(
                PatientWorkspaceState(
                    items=self.state.items,
                    next_cursor=self.state.next_cursor,
                    selected_patient_id=self.state.selected_patient_id,
                    error_key=exc.message_key,
                )
            )

        self.select_patient(receipt.resource_id)
        return self._emit(
            PatientWorkspaceState(
                items=self.state.items,
                next_cursor=self.state.next_cursor,
                selected_patient_id=receipt.resource_id,
                last_receipt=receipt,
            )
        )

    def select_patient(self, patient_id: UUID) -> PatientWorkspaceState:
        """Select a patient UUID and forward it to the scheduling workflow."""
        if self.on_selected is not None:
            self.on_selected(patient_id)
        return self._emit(
            PatientWorkspaceState(
                items=self.state.items,
                next_cursor=self.state.next_cursor,
                selected_patient_id=patient_id,
                last_receipt=self.state.last_receipt,
            )
        )
