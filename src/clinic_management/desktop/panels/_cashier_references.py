"""Read complete, version-consistent cashier projections through the shared client."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import UUID

from clinic_management.desktop.presenters.billing import InvoicePresentation
from clinic_management.domain.shared.errors import DependencyUnavailableError

if TYPE_CHECKING:
    from clinic_management.desktop.views.billing import BillingView

from clinic_management.desktop.clients.references import PaymentPage, ReferenceClient
from clinic_management.desktop.clients.references import PaymentReference as PaymentReference
from clinic_management.desktop.contracts import Selection


async def read_visit(
    references: ReferenceClient,
    selection: Selection,
    consultation: UUID,
    services: tuple[UUID, ...],
) -> Selection:
    """Build a fresh shared selection from authorized IDs and chosen services."""
    visit = await references.billable(consultation)
    return replace(
        selection,
        patient_id=visit.patient_id,
        appointment_id=visit.appointment_id,
        consultation_id=visit.consultation_id,
        service_ids=services,
        invoice_id=None,
    )


@dataclass(frozen=True, slots=True)
class CashierInvoice:
    """Keep the invoice and all authorized payment rows at the same revision."""

    invoice: InvoicePresentation
    page: PaymentPage
    payments: tuple[PaymentReference, ...]

    def payment(self, reference: str) -> PaymentReference | None:
        """Resolve only a payment visible on this invoice."""
        return next((item for item in self.payments if str(item.payment_id) == reference), None)


def _page_scope(page: PaymentPage) -> tuple[UUID, int, bool, bool, bool]:
    """Bind pages to the same invoice version and action grants."""
    return page.invoice_id, page.version, page.can_issue, page.can_record, page.can_reverse


async def _collect(
    references: ReferenceClient, invoice: InvoicePresentation, invoice_id: UUID
) -> CashierInvoice | None:
    """Discard the entire set if any later page has different authorization or version."""
    first = await references.payments(invoice_id)
    if first.invoice_id != invoice_id or first.version != invoice.version:
        return None
    items = list(first.items)
    cursor = first.next_after
    while cursor is not None:
        page = await references.payments(invoice_id, after=cursor)
        if _page_scope(page) != _page_scope(first):
            return None
        items.extend(page.items)
        cursor = page.next_after
    return CashierInvoice(invoice, first, tuple(items))


async def read_invoice(
    view: BillingView, references: ReferenceClient, invoice_id: UUID, locale: str
) -> CashierInvoice:
    """Refetch the invoice and restart pagination once when a concurrent update intervenes."""
    for _ in range(2):
        try:
            invoice = await view.read(invoice_id, locale=locale)
        except DependencyUnavailableError as error:
            if error.message_key != "invoice.projections.changed":
                raise
            continue
        result = await _collect(references, invoice, invoice_id)
        if result is not None:
            return result
    raise DependencyUnavailableError(
        code="DEPENDENCY_UNAVAILABLE", message_key="invoice.ledger.unavailable"
    )
