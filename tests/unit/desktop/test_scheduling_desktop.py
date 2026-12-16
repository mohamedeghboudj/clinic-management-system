"""Unit tests for desktop SchedulingClient, SchedulePresenter and ScheduleView."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from clinic_management.api.scheduling_routes import SchedulingHTTP
from clinic_management.application.contracts.paging import PageRequest
from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.desktop.clients.scheduling import SchedulingClient, TransportClient
from clinic_management.desktop.presenters.scheduling import SchedulePresenter
from clinic_management.desktop.views.scheduling import ScheduleView
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.time_slot import TimeSlot
from tests.unit.api.test_scheduling_http_api import _FakeRequest
from tests.unit.application.test_booking_workflow import _seed_environment


def test_paging_preserves_opaque_schedule_and_resource_cursors() -> None:
    """Forward each page token unchanged alongside its original listing filters."""
    transport = AsyncMock(spec=TransportClient)
    transport.request.return_value = {"items": [], "next_cursor": "next-page"}
    client = SchedulingClient(transport=transport)
    doctor = uuid4()
    day = date(2026, 11, 9)
    page = PageRequest(limit=3, cursor="opaque-page")
    result = asyncio.run(client.schedule(doctor_id=doctor, day=day, page=page))
    assert result.next_cursor == "next-page"
    transport.request.assert_awaited_once_with(
        "GET",
        "/appointments",
        query={
            "doctor_id": str(doctor),
            "day": day.isoformat(),
            "limit": "3",
            "cursor": page.cursor,
        },
    )
    rooms = asyncio.run(client.resources(kind="room", page=page))
    assert rooms.next_cursor == "next-page"
    transport.request.assert_awaited_with(
        "GET", "/booking-resources", query={"kind": "room", "limit": "3", "cursor": page.cursor}
    )


class _LoopbackTransport(TransportClient):
    """Route desktop HTTPS client requests directly to ``SchedulingHTTP``."""

    def __init__(self, http: SchedulingHTTP, principal: Principal) -> None:
        """Bind loopback transport to a handler and verified principal."""
        self._http = http
        self._principal = principal
        self.requests: list[tuple[str, str, UUID | None, int | None]] = []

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
        """Dispatch request to matching ``SchedulingHTTP`` method."""
        import json

        self.requests.append((method, path, key, version))
        headers: dict[str, str] = {}
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        body_text = "" if body is None else json.dumps(body)
        q = query or {}
        if method == "GET" and path == "/booking-resources":
            return await self._http.resources(_FakeRequest(query=q), self._principal)
        if method == "GET" and path == "/appointments":
            return await self._http.schedule(_FakeRequest(query=q), self._principal)
        if method == "POST" and path == "/appointments":
            return await self._http.book(
                _FakeRequest(headers=headers, body_text=body_text), self._principal
            )
        parts = path.strip("/").split("/")
        appt_id = parts[1]
        action = parts[2]
        req = _FakeRequest(
            headers=headers, match_info={"appointment_id": appt_id}, body_text=body_text
        )
        if action == "check-in":
            return await self._http.check_in(req, self._principal)
        if action == "cancel":
            return await self._http.cancel(req, self._principal)
        if action == "reschedule":
            return await self._http.reschedule(req, self._principal)
        return await self._http.complete(req, self._principal)


class TestSchedulingDesktop:
    """Verify desktop client, presenter conflict refetch and change-hint refresh."""

    def test_presenter_loads_books_handles_conflict_and_hint(self) -> None:
        """Presenter renders initial resources, handles overlap conflict and refetches on hint."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)
        transport = _LoopbackTransport(http, principal)
        client = SchedulingClient(transport=transport)
        view = ScheduleView()
        dispatched: list[str] = []

        def _dispatch_ui(fn: object) -> None:
            """Record UI-thread dispatch and invoke callback."""
            dispatched.append("ui")
            fn()  # type: ignore[operator]

        presenter = SchedulePresenter(
            client,
            on_state=view.render,
            dispatch_ui=_dispatch_ui,
        )
        day = date(2026, 11, 9)
        state = asyncio.run(presenter.load_initial(day=day))
        assert len(state.doctors) == 1
        assert len(state.rooms) == 1
        assert state.selected_doctor_id == did
        assert len(dispatched) >= 2

        s1 = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        state = asyncio.run(presenter.book(patient_id=pid, doctor_id=did, room_id=rid, slot=s1))
        assert len(state.appointments) == 1
        assert state.error_code is None
        assert len(view.summary_lines()) == 1

        # Trigger overlap conflict -> error banner populated & schedule refetched
        s_conflict = TimeSlot(
            start=datetime(2026, 11, 9, 9, 15, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 45, tzinfo=UTC),
        )
        conflict_state = asyncio.run(
            presenter.book(patient_id=pid, doctor_id=did, room_id=rid, slot=s_conflict)
        )
        assert conflict_state.error_code == "APPOINTMENT_OVERLAP"
        assert len(conflict_state.appointments) == 1

        # Check-in clears conflict error and advances version
        appt_id = conflict_state.appointments[0].appointment_id
        checked = asyncio.run(presenter.check_in(appointment_id=appt_id, expected_version=0))
        assert checked.error_code is None
        assert checked.appointments[0].version == 1

        # ChangeHint triggers HTTPS refetch
        before_count = len(transport.requests)
        hint = ChangeHint(
            event_id=uuid4(),
            event_type="APPOINTMENT_BOOKED",
            entity_id=appt_id,
            entity_version=1,
        )
        asyncio.run(presenter.handle_change_hint(hint))
        assert len(transport.requests) == before_count + 1

    def test_presenter_reschedule_cancel_complete_and_error(self) -> None:
        """Presenter handles complete, reschedule, cancel, irrelevant hints and errors."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)
        transport = _LoopbackTransport(http, principal)
        client = SchedulingClient(transport=transport)
        view = ScheduleView()
        presenter = SchedulePresenter(client, on_state=view.render)
        asyncio.run(presenter.load_initial(day=date(2026, 11, 9)))

        s1 = TimeSlot(
            start=datetime(2026, 11, 9, 9, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
        )
        booked1 = asyncio.run(presenter.book(patient_id=pid, doctor_id=did, room_id=rid, slot=s1))
        appt1_id = booked1.appointments[0].appointment_id
        asyncio.run(presenter.check_in(appointment_id=appt1_id, expected_version=0))
        completed = asyncio.run(presenter.complete(appointment_id=appt1_id, expected_version=1))
        assert completed.appointments[0].version == 2

        before_count = len(transport.requests)
        asyncio.run(
            presenter.handle_change_hint(
                ChangeHint(
                    event_id=uuid4(),
                    event_type="INVOICE_ISSUED",
                    entity_id=appt1_id,
                    entity_version=1,
                )
            )
        )
        assert len(transport.requests) == before_count

        s2 = TimeSlot(
            start=datetime(2026, 11, 9, 11, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 11, 30, tzinfo=UTC),
        )
        s3 = TimeSlot(
            start=datetime(2026, 11, 9, 12, 0, tzinfo=UTC),
            end=datetime(2026, 11, 9, 12, 30, tzinfo=UTC),
        )
        booked2 = asyncio.run(presenter.book(patient_id=pid, doctor_id=did, room_id=rid, slot=s2))
        appt2_id = booked2.appointments[-1].appointment_id
        resched = asyncio.run(
            presenter.reschedule(appointment_id=appt2_id, slot=s3, expected_version=0)
        )
        assert resched.error_code is None
        cancelled = asyncio.run(
            presenter.cancel(appointment_id=appt2_id, reason="Done", expected_version=1)
        )
        assert cancelled.error_code is None

        err_state = asyncio.run(presenter.check_in(appointment_id=appt2_id, expected_version=2))
        assert err_state.error_code == "INVALID_TRANSITION"

        empty_view = ScheduleView()
        assert empty_view.summary_lines() == ()
        empty_presenter = SchedulePresenter(client, on_state=empty_view.render)
        assert asyncio.run(empty_presenter.refresh_schedule()) == empty_presenter.state
