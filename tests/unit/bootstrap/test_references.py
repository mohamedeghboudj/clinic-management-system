"""Exercise staff reference reads, real grants and versioned ledger semantics."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from clinic_management.api.platform import PREFIX, make_app
from clinic_management.api.references import reference_routes
from clinic_management.application.retry import RetryPolicy
from clinic_management.config.desktop import DesktopSettings
from clinic_management.desktop.clients.references import ReferenceClient
from clinic_management.desktop.clients.visit import VisitClient
from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.shared.errors import NotFoundError, ValidationError
from clinic_management.infrastructure.persistence.references import PostgresReferences
from tests.support.m2_fixtures import make_secretary_principal


def _policy(role: Role, *permissions: Permission) -> AccessPolicy:
    """Use real grants with treating-doctor scope for clinical reads."""
    return AccessPolicy(
        grants=tuple(
            RoleGrant(
                role=role,
                permission=permission,
                scope=AccessScope.ASSIGNED if role is Role.DOCTOR else AccessScope.CLINIC,
                fields=frozenset(),
            )
            for permission in permissions
        )
    )


def _row() -> dict[str, object]:
    """Build a synthetic partially reversed payment with sensitive extra columns."""
    return {
        "patient_id": uuid4(),
        "version": 3,
        "currency": "DZD",
        "id": uuid4(),
        "amount": Decimal("400"),
        "remaining": Decimal("250"),
        "received_at": datetime.now(UTC),
        "method": "CASH",
        "idempotency_key": uuid4(),
        "reason": "private",
        "note": "private",
    }


def test_assigned_visit_and_finalized_billing_projection() -> None:
    """Verify tenant and staff binding, missing records and minimal response fields."""
    runtime = MagicMock()
    connection = runtime.session.return_value.__enter__.return_value
    cursor = connection.execute.return_value
    reader = PostgresReferences(runtime)
    office = make_secretary_principal()
    doctor = replace(office, roles=frozenset({Role.DOCTOR}))
    patient, appointment, visit = uuid4(), uuid4(), uuid4()
    with patch(
        "clinic_management.infrastructure.persistence.references.PostgresAccessRepository"
    ) as access:
        policy = access.return_value.load_policy
        policy.return_value = _policy(Role.DOCTOR, Permission.CLINICAL_READ)
        cursor.fetchone.return_value = {
            "patient_id": patient,
            "consultation_id": visit,
            "status": "COMPLETED",
            "note": "private",
        }
        result = reader.appointment(doctor, appointment)
        runtime.session.assert_called_once_with(doctor.clinic_id)
        assert connection.execute.call_args.args[1] == (
            doctor.clinic_id,
            appointment,
            doctor.staff_id,
        )
        assert result == {
            "patient_id": str(patient),
            "appointment_id": str(appointment),
            "consultation_id": str(visit),
            "status": "COMPLETED",
        }
        cursor.fetchone.return_value["consultation_id"] = None
        assert reader.appointment(doctor, appointment)["consultation_id"] is None
        with pytest.raises(NotFoundError):
            reader.appointment(office, appointment)
        policy.return_value = _policy(Role.SECRETARY, Permission.BILLING_WRITE)
        cursor.fetchone.return_value = {
            "patient_id": patient,
            "appointment_id": appointment,
            "note": "private",
        }
        assert reader.billable(office, visit) == {
            "patient_id": str(patient),
            "appointment_id": str(appointment),
            "consultation_id": str(visit),
        }
        with pytest.raises(NotFoundError):
            reader.billable(doctor, visit)
        cursor.fetchone.return_value = None
        with pytest.raises(NotFoundError):
            reader.appointment(doctor, appointment)
        with pytest.raises(NotFoundError):
            reader.billable(office, visit)


def test_ledger_permissions_and_pages() -> None:
    """Separate a recording cashier from the reversing manager on the same invoice."""
    runtime = MagicMock()
    conn = runtime.session.return_value.__enter__.return_value
    cursor = conn.execute.return_value
    reader = PostgresReferences(runtime)
    office = make_secretary_principal()
    manager = replace(
        office, account_id=uuid4(), membership_id=uuid4(), roles=frozenset({Role.MANAGER})
    )
    invoice = uuid4()
    row = _row()
    with patch(
        "clinic_management.infrastructure.persistence.references.PostgresAccessRepository"
    ) as access:
        policy = access.return_value.load_policy
        policy.return_value = _policy(
            Role.SECRETARY,
            Permission.BILLING_READ,
            Permission.PAYMENT_RECORD,
            Permission.BILLING_WRITE,
        )
        cursor.fetchall.return_value = [row]
        first = reader.payments(office, invoice, None)
        assert first["can_record"] and first["can_issue"] and not first["can_reverse"]
        with pytest.raises(NotFoundError):
            reader.payments(manager, invoice, None)
        policy.return_value = _policy(
            Role.MANAGER, Permission.BILLING_READ, Permission.PAYMENT_REVERSE
        )
        second = reader.payments(manager, invoice, None)
        assert second["can_reverse"] and not second["can_record"] and not second["can_issue"]
        assert (
            first["items"]
            == second["items"]
            == [
                {
                    "payment_id": str(row["id"]),
                    "amount": "400.00",
                    "remaining": "250.00",
                    "received_at": str(row["received_at"]).replace(" ", "T"),
                    "method": "CASH",
                }
            ]
        )
        cursor.fetchall.return_value = [dict(row, id=UUID(int=i)) for i in range(1, 52)]
        page = reader.payments(manager, invoice, None)
        assert page["next_after"] == str(UUID(int=50))
        cursor.fetchall.return_value = [dict(row, id=None)]
        empty = reader.payments(manager, invoice, UUID(int=50))
        assert empty["items"] == [] and empty["next_after"] is None
        assert conn.execute.call_args.args[1] == (
            UUID(int=50),
            UUID(int=50),
            office.clinic_id,
            invoice,
            51,
        )
        cursor.fetchall.return_value = []
        with pytest.raises(NotFoundError):
            reader.payments(manager, invoice, None)


def _wire_page(invoice: UUID, count: int = 1) -> dict[str, object]:
    """Construct an ordered ledger page using the real wire field names."""
    return {
        "invoice_id": str(invoice),
        "version": 4,
        "currency": "DZD",
        "can_record": False,
        "can_reverse": True,
        "can_issue": False,
        "next_after": None,
        "items": [
            {
                "payment_id": str(UUID(int=i)),
                "amount": "400.00",
                "remaining": "250.00",
                "received_at": "2026-01-01T12:00:00+00:00",
                "method": "CASH",
            }
            for i in range(1, count + 1)
        ],
    }


def test_http_identity_and_reference_contracts() -> None:
    """Round-trip all three client methods through authenticated loopback HTTP."""

    async def exercise() -> None:
        """Reject anonymous, malformed and mixed-context reads."""
        actor = make_secretary_principal()
        identity, reader = Mock(), Mock()
        identity.resolve_principal.return_value = actor
        patient, appointment, visit, invoice = uuid4(), uuid4(), uuid4(), uuid4()
        context = {
            "patient_id": str(patient),
            "appointment_id": str(appointment),
            "consultation_id": None,
            "status": "CHECKED_IN",
        }
        reader.appointment.return_value = context
        reader.billable.return_value = dict(context, consultation_id=str(visit))
        reader.payments.return_value = _wire_page(invoice)
        app = make_app(Mock(), identity, reference_routes(reader))
        async with TestServer(app) as server, ClientSession() as session:
            settings = DesktopSettings(
                api_base_url=str(server.make_url(PREFIX)),
                locale="en",
                allow_insecure_localhost=True,
                request_timeout_seconds=4,
            )
            wire = VisitClient(settings, session, lambda: "test", actor.clinic_id, RetryPolicy())
            client = ReferenceClient(wire)
            path = f"{PREFIX}/invoices/{invoice}/payments"
            async with session.get(server.make_url(path)) as denied:
                assert denied.status == 401
            reader.payments.assert_not_called()
            for bad in ("abc", str(UUID(int=0))):
                async with session.get(
                    server.make_url(path + "?after=" + bad), headers=wire.headers()
                ) as invalid:
                    assert invalid.status == 422
            async with session.get(server.make_url(path), headers=wire.headers()) as ok:
                assert ok.headers["Cache-Control"] == "no-store"
            await client.require_visit(
                patient_id=patient, appointment_id=appointment, consultation_id=None
            )
            context["status"] = "SCHEDULED"
            with pytest.raises(ValidationError):
                await client.require_visit(
                    patient_id=patient, appointment_id=appointment, consultation_id=None
                )
            context["consultation_id"] = str(visit)
            context["status"] = "COMPLETED"
            await client.require_visit(
                patient_id=patient, appointment_id=appointment, consultation_id=visit
            )
            with pytest.raises(ValidationError):
                await client.require_visit(
                    patient_id=uuid4(), appointment_id=appointment, consultation_id=visit
                )
            with pytest.raises(ValidationError):
                await client.require_visit(
                    patient_id=patient, appointment_id=appointment, consultation_id=uuid4()
                )
            assert (await client.billable(visit)).patient_id == patient
            reader.billable.assert_called_once_with(actor, visit)
            page = await client.payments(invoice)
            assert page.can_reverse and page.items[0].remaining == Decimal("250.00")
            reader.payments.return_value = _wire_page(invoice, 0)
            assert (await client.payments(invoice, after=UUID(int=1))).items == ()
            reader.payments.assert_called_with(actor, invoice, UUID(int=1))

    asyncio.run(exercise())


def test_client_rejects_invalid_responses() -> None:
    """Fail closed on mismatched IDs, unsafe amounts, flags and pagination."""

    async def exercise() -> None:
        """Validate references before they can reach a widget."""
        wire = AsyncMock()
        client = ReferenceClient(wire)
        wire.request.return_value = {"consultation_id": str(uuid4())}
        with pytest.raises(ValidationError):
            await client.billable(uuid4())
        wire.request.return_value = {}
        with pytest.raises(ValidationError):
            await client.billable(uuid4())
        with pytest.raises(ValidationError):
            await client.require_visit(
                patient_id=uuid4(), appointment_id=uuid4(), consultation_id=None
            )
        invoice = uuid4()
        full = _wire_page(invoice, 50)
        wire.request.return_value = dict(full, next_after=str(UUID(int=50)))
        assert (await client.payments(invoice)).next_after == UUID(int=50)
        page = _wire_page(invoice)
        valid = {
            "payment_id": str(uuid4()),
            "amount": "1.00",
            "remaining": "1.00",
            "method": "CASH",
            "received_at": "2026-01-01T12:00:00+00:00",
        }
        for fields in (
            {"currency": "EUR"},
            {"can_reverse": "false"},
            {"version": True},
            {"items": [None]},
            {"items": [valid, valid]},
            {"items": [dict(valid, remaining="1.01")]},
            {"items": [dict(valid, amount="0.00")]},
            {"items": [dict(valid, amount="NaN")]},
            {"items": [dict(valid, received_at="2026-01-01")]},
            {"next_after": str(uuid4())},
            {"invoice_id": str(UUID(int=0))},
            {"invoice_id": "invalid"},
        ):
            wire.request.return_value = {**page, **fields}
            with pytest.raises(ValidationError):
                await client.payments(invoice)

    asyncio.run(exercise())
