"""Immutable cashier command capture and safe worker results."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from clinic_management.application.contracts.visit import ChangeHint, CommandReceipt
from clinic_management.desktop.clients.billing import BillingClient, decode_receipt
from clinic_management.desktop.clients.visit import PRIOR_WRITE_UNCERTAIN
from clinic_management.desktop.presenters.billing import InvoicePresentation
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)

if TYPE_CHECKING:
    from clinic_management.desktop.contracts import Jobs  # type: ignore[import-not-found, unused-ignore]


class Failure(StrEnum):
    """Worker results that can safely be interpreted on Tk."""

    EXPIRED = "expired"
    DENIED = "denied"
    DENIED_UNRESOLVED = "denied_unresolved"
    CONFLICT = "conflict"
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


async def resolve[T](work: Callable[[], Awaitable[T]]) -> T | Failure:
    """Return a typed result or a safe failure without transferring exceptions."""
    try:
        return await work()
    except AuthenticationError:
        return Failure.EXPIRED
    except (PermissionDeniedError, NotFoundError) as error:
        return (
            Failure.DENIED_UNRESOLVED
            if error.message_key == "command.outcome.denied" or _prior_write_uncertain(error)
            else Failure.DENIED
        )
    except ConflictError as error:
        return Failure.UNAVAILABLE if _prior_write_uncertain(error) else Failure.CONFLICT
    except DependencyUnavailableError:
        return Failure.UNAVAILABLE
    except ValidationError as error:
        return (
            Failure.UNAVAILABLE
            if error.message_key == "api.response.invalid" or _prior_write_uncertain(error)
            else Failure.INVALID
        )


def _prior_write_uncertain(error: ClinicError) -> bool:
    """Keep a lost write unresolved even when its replay returned a definitive error."""
    return error.safe_details.get(PRIOR_WRITE_UNCERTAIN) == "true"


class CashierWork:
    """Own one worker wait and coalesce refreshes for the current cashier selection."""

    def __init__(
        self, jobs: Jobs, current: Callable[[], bool], refresh: Callable[[bool], None]
    ) -> None:
        """Bind the host queue and its current selection guard."""
        self._jobs, self._current, self._refresh = jobs, current, refresh
        self._ticket: object | None = None
        self._cancel: Callable[[], None] | None = None
        self.refresh_queued: bool | None = None

    @property
    def busy(self) -> bool:
        """Report whether the active selection has an in-flight job."""
        return self._ticket is not None

    def stop(self) -> None:
        """Invalidate completions before cancelling the old local wait."""
        cancel, self._cancel = self._cancel, None
        self._ticket = self.refresh_queued = None
        if cancel is not None:
            cancel()

    def submit[T](
        self,
        work: Callable[[], Awaitable[T]],
        done: Callable[[T], None],
        failed: Callable[[Failure], None],
        loading: Callable[[], None],
    ) -> None:
        """Publish only the current job and drain a queued refresh when idle."""
        ticket = self._ticket = object()
        loading()

        def received(result: T | Failure) -> None:
            """Deliver a typed result to the same session and selection that started it."""
            if not self._current() or self._ticket is not ticket:
                return
            self._ticket = self._cancel = None
            if isinstance(result, Failure):
                failed(result)
            else:
                done(result)
            if self.refresh_queued is not None and not self.busy and self._current():
                reconnect, self.refresh_queued = self.refresh_queued, None
                self._refresh(reconnect)

        def worker_failed(_code: str) -> None:
            """Report a worker failure without any transport or payload details."""
            received(Failure.UNAVAILABLE)

        cancel: Callable[[], None] = self._jobs.submit(
            partial(resolve, work), received, worker_failed
        )
        if self._ticket is ticket:
            self._cancel = cancel


@dataclass(frozen=True, slots=True)
class CashierCommand:
    """Bind the original operation, version, key and captured request to one intent."""

    operation: str
    key: UUID
    invoice_id: UUID | None
    version: int | None
    send: Callable[[], Awaitable[dict[str, object]]]
    amount: str | None = None

    @classmethod
    def draft(
        cls, client: BillingClient, patient: UUID, consultation: UUID, services: tuple[UUID, ...]
    ) -> CashierCommand:
        """Capture server-validated visit and service references for a new draft."""
        key = uuid4()
        return cls(
            "draft",
            key,
            None,
            None,
            partial(
                client.draft,
                patient_id=patient,
                consultation_id=consultation,
                service_ids=services,
                key=key,
            ),
        )

    @classmethod
    def issue(
        cls, client: BillingClient, invoice: InvoicePresentation, due: date
    ) -> CashierCommand:
        """Capture a draft's observed version and the selected issue date."""
        key, invoice_id = uuid4(), UUID(invoice.invoice_id)
        send = partial(
            client.issue, invoice_id=invoice_id, due_on=due, key=key, version=invoice.version
        )
        return cls("issue", key, invoice_id, invoice.version, send)

    @classmethod
    def pay(
        cls, client: BillingClient, invoice: InvoicePresentation, amount: str, method: str
    ) -> CashierCommand:
        """Capture the exact payment payload used by VisitClient's keyed retry."""
        key, invoice_id = uuid4(), UUID(invoice.invoice_id)
        send = partial(
            client.pay,
            invoice_id=invoice_id,
            amount={"amount": amount, "currency": "DZD"},
            method=method,
            key=key,
            version=invoice.version,
        )
        return cls("pay", key, invoice_id, invoice.version, send, amount=amount)

    @classmethod
    def reverse(
        cls,
        client: BillingClient,
        invoice: InvoicePresentation,
        payment: UUID,
        amount: str,
        reason: str,
    ) -> CashierCommand:
        """Capture an explicit reversal using the parent invoice's version."""
        key = uuid4()
        send = partial(
            client.reverse,
            payment_id=payment,
            amount={"amount": amount, "currency": "DZD"},
            reason=reason,
            key=key,
            version=invoice.version,
        )
        return cls("reverse", key, UUID(invoice.invoice_id), invoice.version, send)

    async def receipt(self) -> CommandReceipt:
        """Decode the original acknowledgement or VisitClient's same-key replay."""
        return decode_receipt(await self.send())

    def success_message(self) -> str:
        """Describe the effect after its receipt and invoice have been verified."""
        return {
            "draft": "Draft created.",
            "issue": "Invoice issued.",
            "pay": f"Payment confirmed for {self.amount} DZD.",
            "reverse": "Payment reversal confirmed.",
        }[self.operation]

    def matches(self, receipt: CommandReceipt) -> bool:
        """Check key, operation and target version from the server receipt."""
        return (
            receipt.key == self.key
            and receipt.operation == f"BillingWorkflow.{self.operation}"
            and (self.version is None or receipt.resource_version == self.version + 1)
            and (self.operation != "issue" or receipt.resource_id == self.invoice_id)
            and receipt.resource_id.int != 0
        )


def parse_amount(value: str) -> Decimal:
    """Read plain fixed-point DZD text without rounding or accepting exponents."""
    value = value.strip()
    if not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", value):
        raise ValueError("Enter a DZD amount with up to two decimal places.")
    return Decimal(value.replace(",", "."))


def amount_text(value: Decimal) -> str:
    """Return a positive two-place value without performing financial calculations."""
    if not value.is_finite() or value <= 0 or value.as_tuple().exponent not in {0, -1, -2}:
        raise ValueError("Enter a positive DZD amount with up to two decimal places.")
    return f"{value:.2f}"


def valid_draft_references(visit: tuple[UUID, ...], services: tuple[UUID, ...]) -> bool:
    """Check identifier shape and uniqueness before sending the selected references."""
    return (
        bool(services)
        and all(isinstance(item, UUID) and item.int != 0 for item in (*visit, *services))
        and len(set(services)) == len(services)
    )


def relevant_hint(hint: ChangeHint, invoice_id: UUID | None) -> bool:
    """Use only hint metadata, since payment hints omit their parent invoice ID."""
    if invoice_id is None:
        return False
    return hint.event_type in {"PAYMENT_RECORDED", "PAYMENT_REVERSED"} or (
        hint.event_type in {"INVOICE_DRAFTED", "INVOICE_ISSUED"} and hint.entity_id == invoice_id
    )
