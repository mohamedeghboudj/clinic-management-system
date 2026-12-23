"""Tests for clinical HTTP wire validation, endpoint handlers and route registration."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from clinic_management.api.clinical_routes import (
    PREFIX,
    ClinicalHttpHandlers,
    clinical_aiohttp_routes,
)
from clinic_management.api.clinical_schemas import (
    encode_amendment,
    encode_entry,
    encode_money,
    parse_expected_version_header,
    parse_page_query,
)
from clinic_management.domain.clinical.amendment import ClinicalAmendment
from clinic_management.domain.clinical.record_entry import ClinicalEntry
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    PermissionDeniedError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money
from tests.unit.application.test_clinical_workflow import (
    APPT_ID,
    CLINIC_ID,
    DOCTOR_A,
    PATIENT_ID,
    T0,
    _setup_clinic,
)


@dataclass
class _FakeRequest:
    """In-memory HTTP request double compatible with ``HttpRequest`` and keyed access."""

    headers: Mapping[str, str]
    match_info: Mapping[str, str]
    query: Mapping[str, str]
    raw_body: str = ""
    extras: dict[object, object] | None = None

    async def text(self) -> str:
        """Return raw UTF-8 body payload."""
        return self.raw_body

    def __getitem__(self, key: object) -> object:
        """Read aiohttp-style RequestKey context values."""
        assert self.extras is not None
        return self.extras[key]


def test_http_header_query_and_schema_validation() -> None:
    """Verify strict header, query, unknown-field and wire-encoding contracts."""
    assert parse_expected_version_header({"If-Match": '"0"'}) == 0
    assert parse_expected_version_header({"If-Match": '"42"'}) == 42
    for bad in ("0", '"-1"', '"abc"', '""', '"12345678901"'):
        with pytest.raises(ValidationError):
            parse_expected_version_header({"If-Match": bad})

    assert parse_page_query({}).limit == 25
    assert parse_page_query({"limit": "10", "cursor": "tok"}).cursor == "tok"
    for bad_q in ({"extra": "1"}, {"limit": "0"}, {"limit": "101"}, {"limit": "abc"}):
        with pytest.raises(ValidationError):
            parse_page_query(bad_q)

    from decimal import Decimal

    assert encode_money(Money(amount=Decimal("400"), currency="DZD")) == {
        "amount": "400.00",
        "currency": "DZD",
    }
    entry = ClinicalEntry(
        id=uuid4(),
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        consultation_id=None,
        author_id=DOCTOR_A,
        kind="vitals",
        content="BP normal",
        recorded_at=T0,
    )
    from clinic_management.api.clinical_schemas import (
        decode_amend_payload,
        decode_note_payload,
        decode_start_payload,
        parse_uuid,
    )

    sample_hex_id = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    for bad_uid in (123, "bad-uuid", str(sample_hex_id).upper()):
        with pytest.raises(ValidationError):
            parse_uuid(bad_uid, message_key="patient.id.invalid")
    bad_bodies = (
        [1, 2],
        {"appointment_id": str(APPT_ID)},
        {"appointment_id": str(APPT_ID), "note": 99},
    )
    for bad_body in bad_bodies:
        with pytest.raises(ValidationError):
            decode_start_payload(bad_body)
    with pytest.raises(ValidationError):
        decode_note_payload({"note": 123})
    with pytest.raises(ValidationError):
        decode_amend_payload({"reason": 123, "replacement_content": "ok"})
    with pytest.raises(ValidationError):
        decode_amend_payload({"reason": "ok", "replacement_content": 123})
    amendment = ClinicalAmendment(
        id=uuid4(),
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        entry_id=entry.id,
        author_id=DOCTOR_A,
        reason="Updated",
        replacement_content="BP 120/80",
        recorded_at=T0,
    )
    assert encode_entry(entry)["consultation_id"] is None
    assert encode_amendment(amendment)["reason"] == "Updated"


def test_http_handlers_all_nine_endpoints_and_denials() -> None:
    """Exercise all nine clinical endpoints, error mapping and wire narrative omission."""

    async def run() -> None:
        """Execute full HTTP visit round trip and failure scenarios."""
        _, workflow, doc_a, doc_b, secretary = _setup_clinic()
        handlers = ClinicalHttpHandlers(workflow)
        corr = uuid4()

        # Unknown body fields and missing key fail cleanly
        with pytest.raises(ValidationError):
            await handlers.start(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4())},
                    match_info={},
                    query={},
                    raw_body=json.dumps(
                        {"appointment_id": str(APPT_ID), "note": "Ok", "doctor_id": "forged"}
                    ),
                ),
                principal=doc_a,
                correlation_id=corr,
            )
        with pytest.raises(ValidationError):
            await handlers.start(
                _FakeRequest(headers={}, match_info={}, query={}, raw_body="{}"),
                principal=doc_a,
                correlation_id=corr,
            )
        with pytest.raises(ValidationError):
            await handlers.start(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4())},
                    match_info={},
                    query={},
                    raw_body="{not-json",
                ),
                principal=doc_a,
                correlation_id=corr,
            )

        # Secretary denied by direct HTTP request
        with pytest.raises(PermissionDeniedError):
            await handlers.start(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4())},
                    match_info={},
                    query={},
                    raw_body=json.dumps({"appointment_id": str(APPT_ID), "note": "Secretary"}),
                ),
                principal=secretary,
                correlation_id=corr,
            )

        # 1. POST /consultations
        start_res = await handlers.start(
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                match_info={},
                query={},
                raw_body=json.dumps({"appointment_id": str(APPT_ID), "note": "HTTP initial"}),
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        cons_id = str(start_res.body["resource_id"])
        assert start_res.status == 200 and start_res.body["resource_version"] == 0

        # 2. PATCH /consultations/{id}/note + stale conflict
        patch_res = await handlers.save_note(
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4()), "If-Match": '"0"'},
                match_info={"consultation_id": cons_id},
                query={},
                raw_body=json.dumps({"note": "HTTP revised"}),
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        assert patch_res.body["resource_version"] == 1
        with pytest.raises(ConcurrencyError):
            await handlers.save_note(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4()), "If-Match": '"0"'},
                    match_info={"consultation_id": cons_id},
                    query={},
                    raw_body=json.dumps({"note": "Stale"}),
                ),
                principal=doc_a,
                correlation_id=corr,
            )

        # 3. POST /consultations/{id}/finalize (rejects invalid JSON and extra fields)
        with pytest.raises(ValidationError):
            await handlers.finalize(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'},
                    match_info={"consultation_id": cons_id},
                    query={},
                    raw_body="{not-json",
                ),
                principal=doc_a,
                correlation_id=corr,
            )
        with pytest.raises(ValidationError):
            await handlers.finalize(
                _FakeRequest(
                    headers={"Idempotency-Key": str(uuid4()), "If-Match": '"1"'},
                    match_info={"consultation_id": cons_id},
                    query={},
                    raw_body=json.dumps({"extra": 1}),
                ),
                principal=doc_a,
                correlation_id=corr,
            )
        fin_key = str(uuid4())
        fin_res = await handlers.finalize(
            _FakeRequest(
                headers={"Idempotency-Key": fin_key, "If-Match": '"1"'},
                match_info={"consultation_id": cons_id},
                query={},
                raw_body="{}",
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        assert fin_res.body["resource_version"] == 2
        fin_replay = await handlers.finalize(
            _FakeRequest(
                headers={"Idempotency-Key": fin_key, "If-Match": '"1"'},
                match_info={"consultation_id": cons_id},
                query={},
                raw_body="",
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        assert fin_replay.body == fin_res.body

        # 4. GET /consultations/{id}
        cons_res = await handlers.consultation(
            _FakeRequest(headers={}, match_info={"consultation_id": cons_id}, query={}),
            principal=doc_a,
        )
        assert cons_res.body["status"] == "FINAL" and cons_res.body["note"] == "HTTP revised"

        # 5. GET /patients/{id}/history (no narrative exposed; unassigned doctor denied)
        with pytest.raises(PermissionDeniedError):
            await handlers.history(
                _FakeRequest(headers={}, match_info={"patient_id": str(PATIENT_ID)}, query={}),
                principal=doc_b,
            )
        hist_res = await handlers.history(
            _FakeRequest(
                headers={},
                match_info={"patient_id": str(PATIENT_ID)},
                query={"limit": "10"},
            ),
            principal=doc_a,
        )
        items = hist_res.body["items"]
        assert isinstance(items, list) and len(items) == 1
        entry_id = str(items[0]["entry_id"])
        assert "content" not in items[0] and "note" not in items[0]

        # 6. POST /clinical-entries/{id}/amendments & 7. GET /clinical-entries/{id}
        await handlers.amend(
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                match_info={"entry_id": entry_id},
                query={},
                raw_body=json.dumps(
                    {"reason": "Clarify dose", "replacement_content": "HTTP corrected"}
                ),
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        corr_res = await handlers.corrections(
            _FakeRequest(headers={}, match_info={"entry_id": entry_id}, query={}),
            principal=doc_a,
        )
        assert corr_res.body["original"]["content"] == "HTTP revised"  # type: ignore[index]
        assert len(corr_res.body["amendments"]) == 1  # type: ignore[arg-type]

        # 8. POST /prescriptions
        rx_res = await handlers.prescribe(
            _FakeRequest(
                headers={"Idempotency-Key": str(uuid4())},
                match_info={},
                query={},
                raw_body=json.dumps(
                    {
                        "consultation_id": cons_id,
                        "items": [
                            {
                                "medication": {"name": "Med1", "strength": "500mg", "form": "tab"},
                                "dose": "1 tab",
                                "route": "oral",
                                "frequency": "daily",
                                "duration": "7d",
                                "instructions": None,
                            }
                        ],
                    }
                ),
            ),
            principal=doc_a,
            correlation_id=corr,
        )
        assert rx_res.status == 200

        # 9. GET /services
        svc_res = await handlers.services(
            _FakeRequest(headers={}, match_info={}, query={"limit": "10"}),
            principal=secretary,
        )
        assert svc_res.body["items"][0]["unit_price"] == {  # type: ignore[index]
            "amount": "1000.00",
            "currency": "DZD",
        }

    asyncio.run(run())


def test_clinical_aiohttp_route_wiring() -> None:
    """Verify ``clinical_aiohttp_routes`` binds all nine connected-visit paths cleanly."""
    _, workflow, doc_a, _, _ = _setup_clinic()
    registered: list[tuple[str, str, object]] = []

    class _FakeWeb:
        """Minimal aiohttp.web stub capturing RouteDef tuples and JSON calls."""

        @staticmethod
        def json_response(
            data: object,
            *,
            status: int = 200,
            headers: Mapping[str, str] | None = None,
        ) -> dict[str, object]:
            """Return response metadata mapping."""
            return {"status": status, "body": data, "headers": dict(headers or {})}

        @staticmethod
        def get(path: str, handler: object) -> tuple[str, str, object]:
            """Record GET route."""
            entry = ("GET", path, handler)
            registered.append(entry)
            return entry

        @staticmethod
        def post(path: str, handler: object) -> tuple[str, str, object]:
            """Record POST route."""
            entry = ("POST", path, handler)
            registered.append(entry)
            return entry

        @staticmethod
        def patch(path: str, handler: object) -> tuple[str, str, object]:
            """Record PATCH route."""
            entry = ("PATCH", path, handler)
            registered.append(entry)
            return entry

    platform_stub = SimpleNamespace(PRINCIPAL="p", CORRELATION="c")

    def fake_import(name: str) -> object:
        """Supply fake aiohttp.web and platform module keys."""
        if name == "aiohttp.web":
            return _FakeWeb()
        return platform_stub

    with patch("clinic_management.api.clinical_routes.import_module", side_effect=fake_import):
        routes = clinical_aiohttp_routes(workflow)

    assert len(routes) == 9
    paths = {(m, p) for m, p, _ in registered}
    assert ("POST", f"{PREFIX}/consultations") in paths
    assert ("PATCH", f"{PREFIX}/consultations/{{consultation_id}}/note") in paths
    assert ("POST", f"{PREFIX}/consultations/{{consultation_id}}/finalize") in paths
    assert ("POST", f"{PREFIX}/clinical-entries/{{entry_id}}/amendments") in paths
    assert ("POST", f"{PREFIX}/prescriptions") in paths
    assert ("GET", f"{PREFIX}/patients/{{patient_id}}/history") in paths
    assert ("GET", f"{PREFIX}/services") in paths
    assert ("GET", f"{PREFIX}/consultations/{{consultation_id}}") in paths
    assert ("GET", f"{PREFIX}/clinical-entries/{{entry_id}}") in paths

    async def exercise_handlers() -> None:
        """Invoke wrapped POST and GET handlers once through platform keys."""
        post_handler = next(
            h for m, p, h in registered if m == "POST" and p.endswith("/consultations")
        )
        get_handler = next(h for m, p, h in registered if m == "GET" and p.endswith("/services"))
        req = _FakeRequest(
            headers={"Idempotency-Key": str(uuid4())},
            match_info={},
            query={},
            raw_body=json.dumps({"appointment_id": str(APPT_ID), "note": "Wired note"}),
            extras={"p": doc_a, "c": uuid4()},
        )
        post_out = await post_handler(req)  # type: ignore[operator]
        get_out = await get_handler(req)  # type: ignore[operator]
        assert post_out["status"] == 200 and get_out["headers"]["Cache-Control"] == "no-store"

    asyncio.run(exercise_handlers())
