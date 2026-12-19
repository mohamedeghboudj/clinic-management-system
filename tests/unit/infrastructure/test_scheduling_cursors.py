"""Regression checks for scoped scheduling cursors at the repository boundary."""

import base64
import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.domain.shared.errors import ValidationError
from clinic_management.infrastructure.persistence.facilities_repo import PostgresRoomRepository
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
    PostgresSchedulingResources,
)
from tests.unit.infrastructure.test_scheduling_postgres_repos import _QueuedSqlSession

_DAY = date(2026, 11, 9)
_START = datetime(2026, 11, 8, 23, 30, tzinfo=UTC)


def _list(
    db: _QueuedSqlSession,
    kind: str,
    clinic: UUID,
    doctor: UUID,
    *,
    cursor: str | None = None,
    day: date = _DAY,
) -> str | None:
    """Exercise a real repository with two matching rows or an empty next page."""
    page = PageRequest(limit=1, cursor=cursor)
    if kind == "schedule":
        db.queue(rows=[{"timezone": "Africa/Algiers"}])
    if cursor is None:
        db.queue(
            rows=[
                {
                    "clinic_id": clinic,
                    "id": uuid4(),
                    "number": f"R-{n}",
                    "kind": "CONSULTATION",
                    "capacity": 1,
                    "status_reason": None,
                    "status": "SCHEDULED" if kind == "schedule" else "ACTIVE",
                    "doctor_id": doctor,
                    "patient_id": uuid4(),
                    "room_id": uuid4(),
                    "starts_at": _START + timedelta(hours=n),
                    "ends_at": _START + timedelta(hours=n + 1),
                    "version": 0,
                    "family_name": "García",
                    "given_name": f"Test{n}",
                    "specialty": "General",
                }
                for n in range(2)
            ]
        )
    if kind == "rooms":
        return PostgresRoomRepository(db).list_active(clinic, page).next_cursor
    if kind == "doctors":
        return PostgresSchedulingResources(db).list_doctors(clinic, page).next_cursor
    return PostgresAppointmentRepository(db).list_for_doctor(clinic, doctor, day, page).next_cursor


@pytest.mark.parametrize("kind", ["rooms", "doctors", "schedule"])
def test_cursor_resumes_only_its_own_listing_and_clinic(kind: str) -> None:
    """A real first-page cursor resumes the same ordering and rejects every other scope."""
    clinic, doctor = uuid4(), uuid4()
    token = _list(_QueuedSqlSession(), kind, clinic, doctor)
    assert token
    db = _QueuedSqlSession()
    assert _list(db, kind, clinic, doctor, cursor=token) is None
    assert " > (" in db.calls[-1][0]
    if kind == "schedule":
        assert db.calls[-1][1][-3] == _START
    for target in ("schedule", "rooms", "doctors"):
        other = uuid4() if target == kind else clinic
        _expect_invalid(target, other, doctor, token)


def _expect_invalid(kind: str, clinic: UUID, doctor: UUID, token: str, day: date = _DAY) -> None:
    """Invalid page positions must fail before the page SELECT or driver parsing."""
    db = _QueuedSqlSession()
    with pytest.raises(ValidationError) as caught:
        _list(db, kind, clinic, doctor, cursor=token, day=day)
    assert caught.value.code == "INVALID_VALUE"
    assert caught.value.message_key == "paging.cursor.invalid"
    assert all("SELECT timezone" in sql for sql, _ in db.calls)


def test_room_cursor_cannot_be_used_as_an_appointment_timestamp() -> None:
    """Regression for an equal-arity cursor that previously leaked ValueError."""
    clinic, doctor = uuid4(), uuid4()
    token = _list(_QueuedSqlSession(), "rooms", clinic, doctor)
    assert token
    _expect_invalid("schedule", clinic, doctor, token)


@pytest.mark.parametrize("filter_name", ["doctor", "day"])
def test_schedule_cursor_binds_doctor_and_local_day(filter_name: str) -> None:
    """The clinic-local day and doctor stay fixed across pages."""
    clinic, doctor = uuid4(), uuid4()
    token = _list(_QueuedSqlSession(), "schedule", clinic, doctor)
    assert token
    if filter_name == "doctor":
        _expect_invalid("schedule", clinic, uuid4(), token)
    else:
        _expect_invalid("schedule", clinic, doctor, token, _DAY + timedelta(days=1))


def _wire(payload: object) -> str:
    """Build a wire token independently of production encoding."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


@pytest.mark.parametrize("kind", ["schedule", "rooms", "doctors"])
def test_invalid_uuid_and_order_rejected(kind: str) -> None:
    """SQL never receives an invalid UUID or a token for a different ordering."""
    clinic, doctor = uuid4(), uuid4()
    token = _list(_QueuedSqlSession(), kind, clinic, doctor)
    assert token
    scope, order, keys = json.loads(base64.urlsafe_b64decode(token))
    _expect_invalid(kind, clinic, doctor, _wire([scope, order[::-1], keys]))
    _expect_invalid(kind, clinic, doctor, _wire(keys))
    _expect_invalid(kind, clinic, doctor, token + "!")
    for invalid in ("invalid-id", "", None, 1):
        keys[-1] = invalid
        _expect_invalid(kind, clinic, doctor, _wire([scope, order, keys]))


@pytest.mark.parametrize(
    "invalid",
    [
        "not-a-date",
        "2026-11-09T09:00:00",
        "2026-11-08T22:59:59+00:00",
        "2026-11-09T23:00:00+00:00",
    ],
)
def test_invalid_schedule_timestamps(invalid: str) -> None:
    """Reject malformed, naive and out-of-day positions, including the exclusive end."""
    clinic, doctor = uuid4(), uuid4()
    token = _list(_QueuedSqlSession(), "schedule", clinic, doctor)
    assert token
    scope, order, keys = json.loads(base64.urlsafe_b64decode(token))
    keys[0] = invalid
    _expect_invalid("schedule", clinic, doctor, _wire([scope, order, keys]))
