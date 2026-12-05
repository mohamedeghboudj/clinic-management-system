"""Deterministic synthetic clinical and billable-source fixtures published by M4 for M5."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from clinic_management.application.ports.clinical import (
    ClinicalRepository,
    ServiceCatalogRepository,
)
from clinic_management.application.ports.visit_transaction import BillableVisitSource
from clinic_management.domain.clinical.consultation import Consultation
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.shared.money import Money
from tests.support.clinical_fakes import (
    InMemoryBillableVisitSource,
    InMemoryClinicalRepository,
    InMemoryServiceCatalogRepository,
)
from tests.support.store import MemoryStore

CLINIC_ID = UUID("00000000-0000-0000-0000-000000000101")
PATIENT_ID = UUID("00000000-0000-0000-0000-000000000102")
OTHER_PATIENT_ID = UUID("00000000-0000-0000-0000-000000000199")
DOCTOR_ID = UUID("00000000-0000-0000-0000-000000000103")
STAFF_ID = UUID("00000000-0000-0000-0000-000000000104")
APPOINTMENT_ID = UUID("00000000-0000-0000-0000-000000000105")
FINAL_CONSULTATION_ID = UUID("00000000-0000-0000-0000-000000000106")
DRAFT_CONSULTATION_ID = UUID("00000000-0000-0000-0000-000000000107")
ACTIVE_SERVICE_ID = UUID("00000000-0000-0000-0000-000000000108")
INACTIVE_SERVICE_ID = UUID("00000000-0000-0000-0000-000000000109")

FIXED_AT = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
CONSULTATION_PRICE = Money(amount=Decimal("1000.00"), currency="DZD")


def active_consultation_service() -> ServiceCatalogItem:
    """Build a synthetic active consultation catalogue item priced at 1,000.00 DZD."""
    return ServiceCatalogItem(
        id=ACTIVE_SERVICE_ID,
        clinic_id=CLINIC_ID,
        code="CONS-GP-SYN",
        description="Synthetic General Consultation",
        price=CONSULTATION_PRICE,
        duration_minutes=30,
        active=True,
        version=0,
    )


def inactive_service() -> ServiceCatalogItem:
    """Build an inactive synthetic catalogue item ineligible for new billing."""
    return ServiceCatalogItem(
        id=INACTIVE_SERVICE_ID,
        clinic_id=CLINIC_ID,
        code="CONS-ARCH-SYN",
        description="Synthetic Archived Service",
        price=Money(amount=Decimal("500.00"), currency="DZD"),
        duration_minutes=15,
        active=False,
        version=0,
    )


def finalized_consultation() -> Consultation:
    """Build a synthetic finalized consultation ready for billing snapshot verification."""
    return Consultation(
        id=FINAL_CONSULTATION_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        appointment_id=APPOINTMENT_ID,
        doctor_id=DOCTOR_ID,
        note="Synthetic confidential consultation note that must never reach billing.",
        created_at=FIXED_AT,
        updated_at=FIXED_AT + timedelta(minutes=20),
        status=ConsultationStatus.FINAL,
        finalized_at=FIXED_AT + timedelta(minutes=20),
        version=1,
    )


def draft_consultation() -> Consultation:
    """Build a synthetic draft consultation ineligible for invoicing."""
    return Consultation(
        id=DRAFT_CONSULTATION_ID,
        clinic_id=CLINIC_ID,
        patient_id=PATIENT_ID,
        appointment_id=UUID("00000000-0000-0000-0000-000000000110"),
        doctor_id=DOCTOR_ID,
        note="Synthetic incomplete draft consultation.",
        created_at=FIXED_AT,
        updated_at=FIXED_AT,
        status=ConsultationStatus.DRAFT,
        finalized_at=None,
        version=0,
    )


def billable_visit_fixture() -> tuple[
    ClinicalRepository,
    ServiceCatalogRepository,
    BillableVisitSource,
]:
    """Return a pre-seeded deterministic clinical, catalog and ``BillableVisitSource`` bundle."""
    store = MemoryStore()
    clinical = InMemoryClinicalRepository(store)
    catalog = InMemoryServiceCatalogRepository(store)
    clinical.add_consultation(finalized_consultation())
    clinical.add_consultation(draft_consultation())
    catalog.add(active_consultation_service())
    catalog.add(inactive_service())
    source = InMemoryBillableVisitSource(clinical, catalog)
    return clinical, catalog, source
