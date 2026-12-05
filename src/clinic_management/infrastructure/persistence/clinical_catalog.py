"""PostgreSQL catalog repository, billable-visit snapshot and assignment lookups."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from clinic_management.application.clinical.auth import PolicyProvider
from clinic_management.application.clinical.codec import (
    decode_services_cursor,
    encode_services_cursor,
)
from clinic_management.application.clinical.service import ClinicalService
from clinic_management.application.contracts.paging import Page, PageRequest
from clinic_management.application.contracts.visit import ServiceSnapshot
from clinic_management.application.ports.clinical import ServiceCatalogRepository
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.application.ports.visit_transaction import (
    BillableVisitSource,
    TransactionFactory,
    VisitTransaction,
)
from clinic_management.domain.clinical.enums import ConsultationStatus
from clinic_management.domain.clinical.service_catalog import ServiceCatalogItem
from clinic_management.domain.shared.errors import (
    ConcurrencyError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
)
from clinic_management.domain.shared.money import Money
from clinic_management.infrastructure.persistence._clinical_mappers import hydrate_service_item
from clinic_management.infrastructure.persistence.clinical_repo import PostgresClinicalRepository
from clinic_management.infrastructure.persistence.sql import (
    SqlSession,
    as_uuid,
    raise_mapped_db_error,
)

_LIST_ACTIVE_SQL = (
    "SELECT clinic_id, id, code, description, price, currency, duration_minutes, "
    "active, version FROM clinic_app.service "
    "WHERE clinic_id = %s AND active = true "
    "ORDER BY code ASC, id ASC LIMIT %s"
)
_LIST_ACTIVE_CURSOR_SQL = (
    "SELECT clinic_id, id, code, description, price, currency, duration_minutes, "
    "active, version FROM clinic_app.service "
    "WHERE clinic_id = %s AND active = true AND (code, id) > (%s, %s) "
    "ORDER BY code ASC, id ASC LIMIT %s"
)


class PostgresServiceCatalogRepository(ServiceCatalogRepository):
    """Persist and query clinic-scoped billable service catalogue items."""

    def __init__(self, conn: SqlSession, clinic_id: UUID) -> None:
        """Bind service catalog queries to M1's active transaction connection."""
        self.conn = conn
        self.clinic_id = clinic_id

    def _require_clinic(self, clinic_id: UUID) -> None:
        """Reject cross-clinic writes before querying."""
        if clinic_id != self.clinic_id:
            raise PermissionDeniedError(code="ACCESS_DENIED", message_key="clinic.denied")

    def get(self, clinic_id: UUID, service_id: UUID) -> ServiceCatalogItem | None:
        """Retrieve a catalogue item scoped to *clinic_id*."""
        if clinic_id != self.clinic_id:
            return None
        row = self.conn.execute(
            "SELECT clinic_id, id, code, description, price, currency, duration_minutes, "
            "active, version FROM clinic_app.service WHERE clinic_id = %s AND id = %s",
            (clinic_id, service_id),
        ).fetchone()
        return None if row is None else hydrate_service_item(row, clinic_id=clinic_id)

    def add(self, service: ServiceCatalogItem) -> None:
        """Insert a catalogue item (requires schema privilege or elevated test role)."""
        self._require_clinic(service.clinic_id)
        try:
            self.conn.execute(
                "INSERT INTO clinic_app.service "
                "(clinic_id, id, code, description, price, currency, duration_minutes, "
                "active, version) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    service.clinic_id,
                    service.id,
                    service.code,
                    service.description,
                    service.price.amount,
                    service.price.currency,
                    service.duration_minutes,
                    service.active,
                    service.version,
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(exc, conflict_key="clinical.service.already_exists")

    def save(self, service: ServiceCatalogItem, *, expected_version: int) -> None:
        """Update catalogue item price or active state guarded by optimistic versioning."""
        self._require_clinic(service.clinic_id)
        try:
            row = self.conn.execute(
                "UPDATE clinic_app.service "
                "SET code = %s, description = %s, price = %s, currency = %s, "
                "duration_minutes = %s, active = %s, version = version + 1 "
                "WHERE clinic_id = %s AND id = %s AND version = %s "
                "RETURNING version",
                (
                    service.code,
                    service.description,
                    service.price.amount,
                    service.price.currency,
                    service.duration_minutes,
                    service.active,
                    service.clinic_id,
                    service.id,
                    expected_version,
                ),
            ).fetchone()
        except Exception as exc:  # noqa: BLE001 -- mapped safely via SQLSTATE
            raise_mapped_db_error(exc, conflict_key="clinical.service.version_stale")
        if row is not None:
            return
        exists = self.conn.execute(
            "SELECT 1 AS found FROM clinic_app.service WHERE clinic_id = %s AND id = %s",
            (service.clinic_id, service.id),
        ).fetchone()
        if exists is None:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.service.not_found")
        raise ConcurrencyError(code="STALE_VERSION", message_key="clinical.service.version_stale")

    def list_active(self, clinic_id: UUID, page: PageRequest) -> Page[ServiceCatalogItem]:
        """List active services ordered deterministically by ``(code ASC, id ASC)``."""
        cursor_bounds: tuple[str, UUID] | None = None
        if page.cursor is not None:
            cursor_bounds = decode_services_cursor(page.cursor, clinic_id=clinic_id)
        if clinic_id != self.clinic_id:
            return Page(items=(), next_cursor=None)
        if cursor_bounds is None:
            rows = list(self.conn.execute(_LIST_ACTIVE_SQL, (clinic_id, page.limit + 1)).fetchall())
        else:
            cursor_code, cursor_id = cursor_bounds
            rows = list(
                self.conn.execute(
                    _LIST_ACTIVE_CURSOR_SQL,
                    (clinic_id, cursor_code, cursor_id, page.limit + 1),
                ).fetchall()
            )
        has_more = len(rows) > page.limit
        page_rows = rows[: page.limit]
        items = tuple(hydrate_service_item(row, clinic_id=clinic_id) for row in page_rows)
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_services_cursor(clinic_id, code=last.code, service_id=last.id)
        return Page(items=items, next_cursor=next_cursor)


class PostgresBillableVisitSource(BillableVisitSource):
    """Expose finalized consultation service snapshots to billing without clinical notes."""

    def __init__(self, conn: SqlSession, clinic_id: UUID) -> None:
        """Bind billing projection queries to the active transaction connection."""
        self.conn = conn
        self.clinic_id = clinic_id

    def snapshot(
        self,
        clinic_id: UUID,
        patient_id: UUID,
        consultation_id: UUID,
        service_id: UUID,
    ) -> ServiceSnapshot:
        """Verify finalized consultation ownership and project only billable service facts."""
        if clinic_id != self.clinic_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        visit_row = self.conn.execute(
            "SELECT a.patient_id, c.status "
            "FROM clinic_app.consultation c "
            "JOIN clinic_app.appointment a "
            "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
            "WHERE c.clinic_id = %s AND c.id = %s",
            (clinic_id, consultation_id),
        ).fetchone()
        if visit_row is None or as_uuid(visit_row["patient_id"]) != patient_id:
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.consultation.not_found")
        if visit_row["status"] != ConsultationStatus.FINAL.value:
            raise InvalidTransitionError(
                code="INVALID_TRANSITION",
                message_key="clinical.consultation.not_final",
            )
        service_row = self.conn.execute(
            "SELECT id, description, price, currency, active "
            "FROM clinic_app.service WHERE clinic_id = %s AND id = %s",
            (clinic_id, service_id),
        ).fetchone()
        if service_row is None or not bool(service_row["active"]):
            raise NotFoundError(code="NOT_FOUND", message_key="clinical.service.not_found")
        raw_price = service_row["price"]
        price_dec = raw_price if isinstance(raw_price, Decimal) else Decimal(str(raw_price))
        return ServiceSnapshot(
            service_id=as_uuid(service_row["id"]),
            description=str(service_row["description"]),
            unit_price=Money(
                amount=price_dec.quantize(Decimal("0.01")),
                currency=str(service_row["currency"]),
            ),
        )


def postgres_patient_assigned_staff(
    tx: VisitTransaction,
    clinic_id: UUID,
    patient_id: UUID,
) -> frozenset[UUID]:
    """Resolve trusted staff IDs assigned to *patient_id* via appointments or entries."""
    conn: object = getattr(tx, "connection", None)
    if conn is None:
        return frozenset()
    session: SqlSession = conn  # type: ignore[assignment]
    rows = session.execute(
        "SELECT DISTINCT d.staff_id "
        "FROM clinic_app.doctor d "
        "WHERE d.clinic_id = %s AND ("
        "EXISTS ("
        "SELECT 1 FROM clinic_app.appointment a "
        "WHERE a.clinic_id = d.clinic_id AND a.doctor_id = d.id "
        "AND a.patient_id = %s AND a.status IN ('SCHEDULED','CHECKED_IN','COMPLETED')"
        ") OR EXISTS ("
        "SELECT 1 FROM clinic_app.clinical_entry e "
        "LEFT JOIN clinic_app.consultation c "
        "ON c.clinic_id = e.clinic_id AND c.id = e.consultation_id "
        "LEFT JOIN clinic_app.appointment a "
        "ON a.clinic_id = c.clinic_id AND a.id = c.appointment_id "
        "WHERE e.clinic_id = d.clinic_id AND e.author_id = d.id "
        "AND COALESCE(e.standalone_patient_id, a.patient_id) = %s"
        "))",
        (clinic_id, patient_id, patient_id),
    ).fetchall()
    return frozenset(as_uuid(row["staff_id"]) for row in rows)


def bind_clinical_adapters(
    conn: SqlSession,
    clinic_id: UUID,
) -> tuple[
    PostgresClinicalRepository,
    PostgresServiceCatalogRepository,
    PostgresBillableVisitSource,
]:
    """Instantiate clinical, catalog and billing-source adapters on one connection."""
    return (
        PostgresClinicalRepository(conn, clinic_id),
        PostgresServiceCatalogRepository(conn, clinic_id),
        PostgresBillableVisitSource(conn, clinic_id),
    )


def build_postgres_clinical_workflow(
    transactions: TransactionFactory,
    *,
    clock: Clock,
    ids: IdGenerator,
    policy: PolicyProvider | None = None,
) -> ClinicalService:
    """Compose ``ClinicalService`` with explicit PostgreSQL patient-assignment lookup."""
    return ClinicalService(
        transactions,
        clock=clock,
        ids=ids,
        policy=policy,
        assigned_staff=postgres_patient_assigned_staff,
    )
