"""Focused billing view transitions for ambiguous payment outcomes."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import UUID

from clinic_management.desktop.clients.billing import BillingClient
from clinic_management.desktop.presenters.billing import BillingPresenter
from clinic_management.desktop.views.billing import BillingView, BillingViewState
from tests.unit.desktop.test_billing_view import ViewTransport


def test_payment_transport_exhaustion_enters_recovery_without_reposting() -> None:
    """An unresolved keyed payment stays recoverable and does not become a raw error."""
    transport = ViewTransport()
    transport.payment_outcome_unknown = True
    view = BillingView(BillingClient(transport), BillingPresenter())

    model = asyncio.run(
        view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=700),
            version=1,
        )
    )

    assert model.state is BillingViewState.RECOVERING
    assert model.error_message_key == "payment.outcome.unknown"
    assert model.pending_payment_key == UUID(int=700)
    assert [method for method, _path, _value in transport.calls] == ["POST"]

    repeated = asyncio.run(
        view.pay(
            UUID(int=80),
            amount={"amount": "400.00", "currency": "DZD"},
            method="CASH",
            key=UUID(int=701),
            version=1,
        )
    )
    assert repeated is model
    assert [method for method, _path, _value in transport.calls] == ["POST"]

    # Refreshing the invoice or failing status lookup cannot authorize a replacement write.
    failed = asyncio.run(view.recover(UUID(int=80), key=UUID(int=700), attempts=0))
    assert failed.pending_payment_key == UUID(int=700)
    assert asyncio.run(view.recover(UUID(int=80), key=UUID(int=701))) is failed
    refreshed = asyncio.run(view.load(UUID(int=80)))
    assert refreshed.pending_payment_key == UUID(int=700)
    assert (
        asyncio.run(
            view.pay(
                UUID(int=80),
                amount={"amount": "400.00", "currency": "DZD"},
                method="CASH",
                key=UUID(int=702),
                version=2,
            )
        )
        is refreshed
    )
    assert sum(method == "POST" for method, _, _ in transport.calls) == 1

    assert asyncio.run(view.load(UUID(int=999))) is refreshed
    assert (
        asyncio.run(
            view.issue(UUID(int=80), due_on=date(2026, 12, 5), key=UUID(int=703), version=2)
        )
        is refreshed
    )
    assert (
        asyncio.run(
            view.reverse(
                UUID(int=805),
                UUID(int=80),
                amount={"amount": "1.00", "currency": "DZD"},
                reason="Synthetic correction",
                key=UUID(int=704),
                version=2,
            )
        )
        is refreshed
    )
    assert sum(method == "POST" for method, _, _ in transport.calls) == 1
