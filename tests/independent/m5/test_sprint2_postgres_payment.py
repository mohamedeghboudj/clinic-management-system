"""Real PostgreSQL acceptance for concurrent payment submission on a synthetic clinic."""

import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from clinic_management.application.contracts.visit import CommandReceipt
from clinic_management.config.server import load_server_settings
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.infrastructure.persistence.postgres import database
from tests.integration.test_billing_workflow_postgres import Fixture, context, workflow
from tests.support.billing_fixtures import money

pytestmark = pytest.mark.integration


def test_two_sessions_submitting_same_command_commit_one_payment() -> None:
    """Two sessions for one cashier commit exactly one payment, receipt, audit and event."""
    if os.getenv("CLINIC_TEST_BILLING_WORKFLOW") != "1" or not os.getenv("CLINIC_TEST_CLINIC"):
        pytest.skip("Requires an isolated synthetic platform-test clinic and the billing test flag")
    clinic = UUID(os.environ["CLINIC_TEST_CLINIC"])
    db = database(load_server_settings(os.environ))
    fixture = Fixture(db, clinic)
    invoice, key = fixture.new_invoice(), uuid4()

    service = workflow(db, clinic)
    barrier = Barrier(2)

    def submit() -> CommandReceipt:
        """Submit the original command from an independent transaction."""
        barrier.wait(timeout=15)
        return service.pay(
            context(fixture.principal, key),
            invoice_id=invoice,
            amount=money("400"),
            method=PaymentMethod.CASH,
            expected_version=0,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(submit) for _ in range(2)]
        first, replay = (attempt.result(timeout=30) for attempt in attempts)
    assert first == replay
    assert service.balance(fixture.principal, invoice_id=invoice).outstanding.amount == Decimal(
        "600"
    )
    with db.session(clinic) as conn:
        persisted = conn.execute(
            "SELECT (SELECT count(*) FROM clinic_app.payment "
            "WHERE clinic_id=%s AND invoice_id=%s) AS payments,"
            "(SELECT count(*) FROM clinic_app.command_receipt "
            "WHERE clinic_id=%s AND actor_id=%s AND command_key=%s) AS receipts,"
            "(SELECT count(*) FROM clinic_app.audit_entry "
            "WHERE clinic_id=%s AND resource_id=%s) AS audits,"
            "(SELECT count(*) FROM clinic_app.outbox_event "
            "WHERE clinic_id=%s AND entity_id=%s) AS events",
            (
                clinic,
                invoice,
                clinic,
                fixture.principal.account_id,
                key,
                clinic,
                first.resource_id,
                clinic,
                first.resource_id,
            ),
        ).fetchone()
    assert persisted == {"payments": 1, "receipts": 1, "audits": 1, "events": 1}
