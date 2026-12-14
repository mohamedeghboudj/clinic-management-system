"""Unit tests for scheduling HTTP schemas, handlers and route registration."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest

from clinic_management.api.scheduling_routes import HttpRequest, SchedulingHTTP, scheduling_routes
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ValidationError
from tests.unit.application.test_booking_workflow import _seed_environment


@dataclass
class _FakeRequest:
    """In-memory HTTP request satisfying ``HttpRequest`` structurally."""

    headers: dict[str, str] = field(default_factory=dict)
    match_info: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)
    body_text: str = ""

    async def text(self) -> str:
        """Return raw request body."""
        return self.body_text


def _run(coro: Coroutine[object, object, dict[str, object]]) -> dict[str, object]:
    """Execute an async handler coroutine synchronously in unit tests."""
    return asyncio.run(coro)


class TestSchedulingHTTP:
    """Verify all 7 scheduling HTTP endpoints and wire validation."""

    def test_full_http_lifecycle_and_route_defs(self) -> None:
        """Book, check-in, reschedule, cancel, schedule and resources work over HTTP."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)

        book_req = _FakeRequest(
            headers={"Idempotency-Key": str(UUID(int=1001))},
            body_text=json.dumps(
                {
                    "patient_id": str(pid),
                    "doctor_id": str(did),
                    "room_id": str(rid),
                    "slot": {
                        "start": "2026-11-09T09:00:00+00:00",
                        "end": "2026-11-09T09:30:00+00:00",
                    },
                }
            ),
        )
        booked = _run(http.book(book_req, principal))
        appt_id = str(booked["resource_id"])
        assert booked["resource_version"] == 0
        assert booked["operation"] == "BookingWorkflow.book"

        resched_req = _FakeRequest(
            headers={"Idempotency-Key": str(UUID(int=1002)), "If-Match": '"0"'},
            match_info={"appointment_id": appt_id},
            body_text=json.dumps(
                {
                    "slot": {
                        "start": "2026-11-09T10:00:00+00:00",
                        "end": "2026-11-09T10:30:00+00:00",
                    }
                }
            ),
        )
        resched = _run(http.reschedule(resched_req, principal))
        assert resched["resource_version"] == 1

        checkin_req = _FakeRequest(
            headers={"Idempotency-Key": str(UUID(int=1003)), "If-Match": '"1"'},
            match_info={"appointment_id": appt_id},
        )
        checked = _run(http.check_in(checkin_req, principal))
        assert checked["resource_version"] == 2

        complete_req = _FakeRequest(
            headers={"Idempotency-Key": str(UUID(int=1004)), "If-Match": '"2"'},
            match_info={"appointment_id": appt_id},
        )
        completed = _run(http.complete(complete_req, principal))
        assert completed["resource_version"] == 3

        sched_req = _FakeRequest(query={"doctor_id": str(did), "day": "2026-11-09", "limit": "10"})
        sched = _run(http.schedule(sched_req, principal))
        assert len(sched["items"]) == 1  # type: ignore[arg-type]

        res_req = _FakeRequest(query={"kind": "doctor"})
        resources = _run(http.resources(res_req, principal))
        assert len(resources["items"]) == 1  # type: ignore[arg-type]

        def _wrap(
            handler: Callable[[HttpRequest, Principal, UUID], Awaitable[dict[str, object]]],
        ) -> Callable[[object], Awaitable[object]]:
            """Wrap handler for route registration test."""

            async def _inner(_req: object) -> object:
                """Return wrapped handler."""
                return handler

            return _inner

        routes = scheduling_routes(http, _wrap)
        assert len(routes) == 7

    def test_cancel_and_invalid_headers_or_unknown_fields(self) -> None:
        """Missing headers, malformed If-Match, and unknown JSON fields raise ValidationError."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)

        with pytest.raises(ValidationError):
            _run(http.book(_FakeRequest(headers={}, body_text="{}"), principal))

        with pytest.raises(ValidationError):
            _run(
                http.book(
                    _FakeRequest(
                        headers={"Idempotency-Key": str(uuid4())},
                        body_text=json.dumps(
                            {
                                "patient_id": str(pid),
                                "doctor_id": str(did),
                                "room_id": str(rid),
                                "slot": {
                                    "start": "2026-11-09T09:00:00+00:00",
                                    "end": "2026-11-09T09:30:00+00:00",
                                },
                                "unexpected": True,
                            }
                        ),
                    ),
                    principal,
                )
            )

        with pytest.raises(ValidationError):
            _run(
                http.cancel(
                    _FakeRequest(
                        headers={"Idempotency-Key": str(uuid4()), "If-Match": "0"},
                        match_info={"appointment_id": str(uuid4())},
                        body_text=json.dumps({"reason": "Cancelled"}),
                    ),
                    principal,
                )
            )

    def test_cancel_success_and_wire_schema_validation_branches(self) -> None:
        """Cancel succeeds over HTTP and malformed JSON/headers/query raise ValidationError."""
        _store, service, _pub, principal, _cid, pid, did, rid = _seed_environment()
        http = SchedulingHTTP(workflow=service)

        book_req = _FakeRequest(
            headers={"Idempotency-Key": str(UUID(int=2001))},
            body_text=json.dumps(
                {
                    "patient_id": str(pid),
                    "doctor_id": str(did),
                    "room_id": str(rid),
                    "slot": {
                        "start": "2026-11-09T09:00:00+00:00",
                        "end": "2026-11-09T09:30:00+00:00",
                    },
                }
            ),
        )
        appt_id = str(_run(http.book(book_req, principal))["resource_id"])
        cancelled = _run(
            http.cancel(
                _FakeRequest(
                    headers={"Idempotency-Key": str(UUID(int=2002)), "If-Match": '"0"'},
                    match_info={"appointment_id": appt_id},
                    body_text=json.dumps({"reason": "Patient unavailable"}),
                ),
                principal,
            )
        )
        assert cancelled["resource_version"] == 1

        # Invalid JSON body, invalid Idempotency-Key UUID, non-str/bad UUID
        for bad_req in (
            _FakeRequest(headers={"Idempotency-Key": str(uuid4())}, body_text="not-json"),
            _FakeRequest(headers={"Idempotency-Key": "not-a-uuid"}, body_text="{}"),
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                body_text=json.dumps(
                    {
                        "patient_id": 123,
                        "doctor_id": str(did),
                        "room_id": str(rid),
                        "slot": {
                            "start": "2026-11-09T09:00:00+00:00",
                            "end": "2026-11-09T09:30:00+00:00",
                        },
                    }
                ),
            ),
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                body_text=json.dumps(
                    {
                        "patient_id": "bad-uuid",
                        "doctor_id": str(did),
                        "room_id": str(rid),
                        "slot": {
                            "start": "2026-11-09T09:00:00+00:00",
                            "end": "2026-11-09T09:30:00+00:00",
                        },
                    }
                ),
            ),
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                body_text=json.dumps(
                    {
                        "patient_id": str(pid),
                        "doctor_id": str(did),
                        "room_id": str(rid),
                        "slot": "not-a-dict",
                    }
                ),
            ),
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                body_text=json.dumps(
                    {
                        "patient_id": str(pid),
                        "doctor_id": str(did),
                        "room_id": str(rid),
                        "slot": {"start": 1, "end": 2},
                    }
                ),
            ),
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                body_text=json.dumps(
                    {
                        "patient_id": str(pid),
                        "doctor_id": str(did),
                        "room_id": str(rid),
                        "slot": {"start": "bad-iso", "end": "bad-iso"},
                    }
                ),
            ),
        ):
            with pytest.raises(ValidationError):
                _run(http.book(bad_req, principal))

        with pytest.raises(ValidationError):
            _run(
                http.cancel(
                    _FakeRequest(
                        headers={"Idempotency-Key": str(uuid4()), "If-Match": '"0"'},
                        match_info={"appointment_id": appt_id},
                        body_text=json.dumps({"reason": "   "}),
                    ),
                    principal,
                )
            )
        with pytest.raises(ValidationError):
            _run(
                http.schedule(
                    _FakeRequest(query={"doctor_id": str(did), "day": "bad-day"}), principal
                )
            )
        with pytest.raises(ValidationError):
            _run(
                http.schedule(
                    _FakeRequest(query={"doctor_id": str(did), "day": "2026-11-09", "limit": "x"}),
                    principal,
                )
            )
        with pytest.raises(ValidationError):
            _run(http.resources(_FakeRequest(query={"kind": "bed"}), principal))
