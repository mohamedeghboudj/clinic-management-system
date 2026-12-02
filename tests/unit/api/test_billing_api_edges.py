"""D4 edge coverage for billing route validation and projections."""

from __future__ import annotations

from uuid import UUID

import pytest

from clinic_management.api.billing import (
    BillingApi,
    _body,
    _date,
    _error_status,
    _header,
    _if_match,
    _method,
    _money,
    _text,
    _uuid,
    _uuid_tuple,
)
from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.domain.access.enums import Role
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.enums import InvoiceStatus, PaymentMethod
from clinic_management.domain.shared.errors import ClinicError, ValidationError
from tests.support.billing_fixtures import FIXED_TIME, PATIENT_ID, money
from tests.unit.api.test_billing_api import CommandReader, IDs, headers, workflow


def principal() -> Principal:
    """Create a synthetic cashier principal for API edge tests."""
    return Principal(
        account_id=UUID(int=50),
        clinic_id=UUID(int=10),
        membership_id=UUID(int=51),
        staff_id=UUID(int=52),
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def test_route_dispatches_issue_payment_reversal_summary_and_balance() -> None:
    """All D4 billing routes use the shared workflow and frozen headers."""
    api = BillingApi(workflow(), CommandReader(None), IDs())
    draft = api.handle(
        "POST",
        "/api/v1/invoices",
        principal=principal(),
        headers=headers(key=UUID(int=1000)),
        body={
            "patient_id": str(PATIENT_ID),
            "consultation_id": str(UUID(int=30)),
            "service_ids": [str(UUID(int=40)), str(UUID(int=41))],
        },
    )
    invoice_id = UUID(str(draft.body["resource_id"]))
    issued = api.handle(
        "POST",
        f"/api/v1/invoices/{invoice_id}/issue",
        principal=principal(),
        headers=headers(key=UUID(int=1001), version=0),
        body={"due_on": FIXED_TIME.date().isoformat()},
    )
    paid = api.handle(
        "POST",
        f"/api/v1/invoices/{invoice_id}/payments",
        principal=principal(),
        headers=headers(key=UUID(int=1002), version=1),
        body={"amount": {"amount": "400.00", "currency": "DZD"}, "method": "CASH"},
    )
    summary = api.handle(
        "GET",
        f"/api/v1/invoices/{invoice_id}",
        principal=principal(),
        headers=headers(),
    )
    balance = api.handle(
        "GET",
        f"/api/v1/invoices/{invoice_id}/balance",
        principal=principal(),
        headers=headers(),
    )
    payment_id = str(paid.body.get("resource_id"))
    reversed_result = api.handle(
        "POST",
        f"/api/v1/payments/{payment_id}/reversals",
        principal=principal(),
        headers=headers(key=UUID(int=1003), version=2),
        body={"amount": {"amount": "100.00", "currency": "DZD"}, "reason": "Correction"},
    )

    assert issued.status == 200
    assert summary.status == 200
    assert balance.status == 200
    assert reversed_result.status == 200
    assert summary.body["version"] == 2
    assert str(balance.body.get("outstanding")) == "{'amount': '600.00', 'currency': 'DZD'}"


def test_headers_and_route_failures_are_safe() -> None:
    """Malformed transport inputs map to validation or not-found responses."""
    api = BillingApi(workflow(), CommandReader(None), IDs())
    cases: tuple[tuple[dict[str, str], int], ...] = (
        ({}, 422),
        ({**headers(key=UUID(int=1100)), "If-Match": "2"}, 422),
        ({**headers(key=UUID(int=1101)), "If-Match": '"-1"'}, 422),
        ({**headers(key=UUID(int=1102)), "X-Clinic-ID": str(UUID(int=999))}, 403),
    )
    for request_headers, expected in cases:
        response = api.handle(
            "POST",
            "/api/v1/invoices",
            principal=principal(),
            headers=request_headers,
            body={},
        )
        assert response.status == expected
    route = api.handle(
        "GET",
        "/wrong/v1/invoices/00000000-0000-0000-0000-000000000001",
        principal=principal(),
        headers=headers(),
    )
    assert route.status == 404


def test_scalar_transport_helpers_reject_wrong_shapes() -> None:
    """Body and scalar decoders reject floats, unknown methods and malformed IDs."""
    with pytest.raises(ValidationError):
        _body({}, {"required"})
    with pytest.raises(ValidationError):
        _header({}, "authorization")
    with pytest.raises(ValidationError):
        _if_match({"If-Match": "2"})
    with pytest.raises(ValidationError):
        _uuid(12, "id.invalid")
    with pytest.raises(ValidationError):
        _uuid_tuple("not-list", "ids.invalid")
    with pytest.raises(ValidationError):
        _date("bad", "date.invalid")
    with pytest.raises(ValidationError):
        _text("", "text.invalid")
    with pytest.raises(ValidationError):
        _money({"amount": 1.2, "currency": "DZD"})
    with pytest.raises(ValidationError):
        _method("UNKNOWN")
    assert _if_match({'If-Match': '"3"'}) == 3
    assert _method("CASH") is PaymentMethod.CASH


def test_projection_helpers_encode_optional_values_and_unknown_error() -> None:
    """Projection helpers preserve nullable due dates and default unknown errors."""
    from clinic_management.api.billing import _encode_summary

    summary = InvoiceSummary(
        invoice_id=UUID(int=1),
        patient_id=PATIENT_ID,
        number=None,
        status=InvoiceStatus.DRAFT,
        total=money("0"),
        outstanding=money("0"),
        due_on=None,
        version=0,
    )
    assert _encode_summary(summary)["due_on"] is None
    assert _error_status(ClinicError(code="UNKNOWN", message_key="unknown")) == 500
