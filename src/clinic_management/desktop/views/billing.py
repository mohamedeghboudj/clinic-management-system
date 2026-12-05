"""Billing view state and GUI-facing actions for the staff desktop."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from uuid import UUID

from clinic_management.desktop.clients.billing import BillingClient, RecoveryResult, RecoveryState
from clinic_management.desktop.presenters.billing import BillingPresenter, InvoicePresentation
from clinic_management.domain.shared.errors import DependencyUnavailableError


class BillingViewState(StrEnum):
    """Finite states rendered by the billing screen."""

    LOADING = "LOADING"
    READY = "READY"
    SAVING = "SAVING"
    RECOVERING = "RECOVERING"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class BillingViewModel:
    """Display-only state for invoice details, payment entry and recovery."""

    state: BillingViewState
    invoice_id: UUID | None = None
    presentation: InvoicePresentation | None = None
    error_message_key: str | None = None
    recovery: RecoveryResult | None = None
    pending_payment_key: UUID | None = None


class BillingView:
    """Coordinate billing screen actions without owning transport or business rules."""

    def __init__(self, client: BillingClient, presenter: BillingPresenter) -> None:
        """Bind the screen to the shared billing facade and presenter."""
        self._client = client
        self._presenter = presenter
        self._model = BillingViewModel(state=BillingViewState.LOADING)

    @property
    def model(self) -> BillingViewModel:
        """Return the latest immutable view model."""
        return self._model

    async def load(self, invoice_id: UUID, *, locale: str = "en_US") -> BillingViewModel:
        """Load an authorized invoice summary and balance for the screen."""
        if self._model.pending_payment_key and self._model.invoice_id != invoice_id:
            return self._model
        self._model = BillingViewModel(
            state=BillingViewState.LOADING,
            invoice_id=invoice_id,
            pending_payment_key=self._model.pending_payment_key,
        )
        try:
            summary = await self._client.summary(invoice_id)
            balance = await self._client.balance(invoice_id)
        except Exception as exc:  # noqa: BLE001 -- view exposes only a safe key
            self._model = BillingViewModel(
                state=BillingViewState.ERROR,
                invoice_id=invoice_id,
                error_message_key=getattr(exc, "message_key", "api.request.failed"),
                pending_payment_key=self._model.pending_payment_key,
            )
        else:
            self._model = BillingViewModel(
                state=BillingViewState.READY,
                invoice_id=invoice_id,
                presentation=self._presenter.present(summary, balance, locale=locale),
                pending_payment_key=self._model.pending_payment_key,
            )
        return self._model

    async def issue(
        self,
        invoice_id: UUID,
        *,
        due_on: date,
        key: UUID,
        version: int,
        locale: str = "en_US",
    ) -> BillingViewModel:
        """Issue the invoice and reload its authorized financial projection."""
        if self._model.pending_payment_key is not None:
            return self._model
        self._model = BillingViewModel(state=BillingViewState.SAVING, invoice_id=invoice_id)
        try:
            await self._client.issue(invoice_id=invoice_id, due_on=due_on, key=key, version=version)
        except Exception as exc:  # noqa: BLE001 -- view exposes only a safe key
            self._model = BillingViewModel(
                state=BillingViewState.ERROR,
                invoice_id=invoice_id,
                error_message_key=getattr(exc, "message_key", "api.request.failed"),
                pending_payment_key=None,
            )
            return self._model
        return await self.load(invoice_id, locale=locale)

    async def pay(
        self,
        invoice_id: UUID,
        *,
        amount: dict[str, object],
        method: str,
        key: UUID,
        version: int,
        locale: str = "en_US",
    ) -> BillingViewModel:
        """Record a partial or full payment and reload the balance."""
        if self._model.pending_payment_key is not None:
            return self._model
        self._model = BillingViewModel(
            state=BillingViewState.SAVING,
            invoice_id=invoice_id,
            pending_payment_key=key,
        )
        try:
            await self._client.pay(
                invoice_id=invoice_id,
                amount=amount,
                method=method,
                key=key,
                version=version,
            )
        except DependencyUnavailableError:
            self._model = BillingViewModel(
                state=BillingViewState.RECOVERING,
                invoice_id=invoice_id,
                error_message_key="payment.outcome.unknown",
                pending_payment_key=key,
            )
            return self._model
        except Exception as exc:  # noqa: BLE001 -- view exposes only a safe key
            self._model = BillingViewModel(
                state=BillingViewState.ERROR,
                invoice_id=invoice_id,
                error_message_key=getattr(exc, "message_key", "api.request.failed"),
                pending_payment_key=None,
            )
            return self._model
        loaded = await self.load(invoice_id, locale=locale)
        self._model = replace(loaded, pending_payment_key=None)
        return self._model

    async def reverse(
        self,
        payment_id: UUID,
        invoice_id: UUID,
        *,
        amount: dict[str, object],
        reason: str,
        key: UUID,
        version: int,
        locale: str = "en_US",
    ) -> BillingViewModel:
        """Reverse a payment and reload the authorized invoice projection."""
        if self._model.pending_payment_key is not None:
            return self._model
        self._model = BillingViewModel(state=BillingViewState.SAVING, invoice_id=invoice_id)
        try:
            await self._client.reverse(
                payment_id=payment_id,
                amount=amount,
                reason=reason,
                key=key,
                version=version,
            )
        except Exception as exc:  # noqa: BLE001 -- view exposes only a safe key
            self._model = BillingViewModel(
                state=BillingViewState.ERROR,
                invoice_id=invoice_id,
                error_message_key=getattr(exc, "message_key", "api.request.failed"),
                pending_payment_key=None,
            )
            return self._model
        return await self.load(invoice_id, locale=locale)

    async def recover(
        self,
        invoice_id: UUID,
        *,
        key: UUID,
        attempts: int = 3,
        locale: str = "en_US",
    ) -> BillingViewModel:
        """Resolve an unknown payment outcome and refresh authorized financial data."""
        if self._model.pending_payment_key is not None and (
            key != self._model.pending_payment_key or invoice_id != self._model.invoice_id
        ):
            return self._model
        self._model = BillingViewModel(
            state=BillingViewState.RECOVERING,
            invoice_id=invoice_id,
            pending_payment_key=key,
        )
        try:
            result = await self._client.recover_payment(
                key=key,
                invoice_id=invoice_id,
                attempts=attempts,
            )
        except Exception as exc:  # noqa: BLE001 -- view exposes only a safe key
            self._model = BillingViewModel(
                state=BillingViewState.ERROR,
                invoice_id=invoice_id,
                error_message_key=getattr(exc, "message_key", "payment.recovery.failed"),
                pending_payment_key=key,
            )
            return self._model
        if result.state is RecoveryState.COMPLETED and result.summary and result.balance:
            presentation = self._presenter.present(result.summary, result.balance, locale=locale)
            self._model = BillingViewModel(
                state=BillingViewState.READY,
                invoice_id=invoice_id,
                presentation=presentation,
                recovery=result,
                pending_payment_key=None,
            )
        else:
            self._model = BillingViewModel(
                state=BillingViewState.RECOVERING,
                invoice_id=invoice_id,
                recovery=result,
                error_message_key=self._presenter.recovery_message(result),
                pending_payment_key=key,
            )
        return self._model
