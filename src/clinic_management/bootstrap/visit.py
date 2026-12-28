"""Assemble the connected clinic API for the platform's --adapters entry point."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from aiohttp import web

from clinic_management.api.people import patient_routes
from clinic_management.api.platform import CORRELATION, PRINCIPAL, Resolver
from clinic_management.api.references import reference_routes
from clinic_management.api.scheduling_routes import HttpRequest, SchedulingHTTP, scheduling_routes
from clinic_management.application.people import PatientService
from clinic_management.application.ports.visit_transaction import VisitTransaction
from clinic_management.application.scheduling.service import BookingService, SchedulingTransaction
from clinic_management.bootstrap.adapters import FeatureAdapters
from clinic_management.bootstrap.connected_features import ConnectedFeatures
from clinic_management.config.server import load_server_settings
from clinic_management.domain.access.enums import Permission
from clinic_management.domain.access.policy import AccessPolicy, ResourceContext
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import PermissionDeniedError
from clinic_management.infrastructure.clock import SystemClock
from clinic_management.infrastructure.identity.supabase import SupabaseIdentityProvider
from clinic_management.infrastructure.identity_ids import UuidGenerator
from clinic_management.infrastructure.persistence.access import PostgresAccessRepository
from clinic_management.infrastructure.persistence.billing.invoice import PostgresInvoiceRepository
from clinic_management.infrastructure.persistence.billing.numbering import (
    PostgresInvoiceNumberGenerator,
)
from clinic_management.infrastructure.persistence.billing.payment import PostgresPaymentRepository
from clinic_management.infrastructure.persistence.clinical_catalog import bind_clinical_adapters
from clinic_management.infrastructure.persistence.facilities_repo import (
    PostgresClinicRepository,
    PostgresRoomRepository,
)
from clinic_management.infrastructure.persistence.people import (
    PostgresPatientRepository,
    PostgresPersonRepository,
    PostgresStaffRepository,
)
from clinic_management.infrastructure.persistence.postgres import Database, Session, database
from clinic_management.infrastructure.persistence.references import PostgresReferences
from clinic_management.infrastructure.persistence.scheduling_repo import (
    PostgresAppointmentRepository,
    PostgresSchedulingResources,
)
from clinic_management.infrastructure.persistence.transaction import (
    PostgresTransaction,
    PostgresTransactions,
    Repositories,
)


def repositories(connection: Session, clinic_id: UUID) -> Repositories:
    """Bind every repository to the same tenant-scoped transaction connection."""
    clinical, catalog, source = bind_clinical_adapters(connection, clinic_id)
    return Repositories(
        persons=PostgresPersonRepository(connection, clinic_id),
        patients=PostgresPatientRepository(connection, clinic_id),
        staff=PostgresStaffRepository(connection, clinic_id),
        clinics=PostgresClinicRepository(connection),
        rooms=PostgresRoomRepository(connection),
        appointments=PostgresAppointmentRepository(connection),
        clinical=clinical,
        catalog=catalog,
        billing_source=source,
        invoices=PostgresInvoiceRepository(connection),
        payments=PostgresPaymentRepository(connection),
        numbers=PostgresInvoiceNumberGenerator(connection),
    )


def _policy(tx: VisitTransaction, clinic_id: UUID) -> AccessPolicy:
    """Read grants inside the caller's clinic transaction."""
    connection = cast(PostgresTransaction, tx).connection
    return PostgresAccessRepository(connection, clinic_id).load_policy(clinic_id)


@dataclass(frozen=True, kw_only=True)
class CurrentPolicy(AccessPolicy):
    """Resolve grants for services that authorize before opening their workflow transaction."""

    runtime: Database

    def load(self, clinic_id: UUID) -> AccessPolicy:
        """Avoid reusing permissions between clinics or across requests."""
        with self.runtime.session(clinic_id) as conn:
            return PostgresAccessRepository(conn, clinic_id).load_policy(clinic_id)

    def require(self, principal: Principal, action: Permission, resource: ResourceContext) -> None:
        """Require a grant for this principal and verified resource."""
        self.load(principal.clinic_id).require(principal, action, resource)

    def allowed_fields(
        self, principal: Principal, action: Permission, resource: ResourceContext
    ) -> frozenset[str]:
        """Read the current field mask for a resource."""
        return self.load(principal.clinic_id).allowed_fields(principal, action, resource)


def _schedule_route(
    handle: Callable[[HttpRequest, Principal, UUID], Awaitable[dict[str, object]]],
) -> Callable[[object], Awaitable[object]]:
    """Use only the authenticated context established by the platform middleware."""

    async def route(raw: object) -> web.Response:
        """Serialize a scheduling result without caching staff data."""
        request = cast(web.Request, raw)
        body = await handle(cast(HttpRequest, request), request[PRINCIPAL], request[CORRELATION])
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    return route


def _resources(tx: SchedulingTransaction) -> PostgresSchedulingResources:
    """Use the transaction connection for scheduling exceptions and doctor listings."""
    return PostgresSchedulingResources(cast(PostgresTransaction, tx).connection)


def _number(tx: VisitTransaction, clinic_id: UUID) -> str:
    """Allocate a patient number under the registration transaction lock."""
    return cast(PostgresPatientRepository, tx.patients).next_patient_number(clinic_id)


def compose(runtime: Database, identity: Resolver) -> FeatureAdapters:
    """Combine all visit operations and protect receipt and notification lookups."""
    clock, ids = SystemClock(), UuidGenerator()
    policy = CurrentPolicy(grants=(), runtime=runtime)
    connected = ConnectedFeatures(repositories, identity, policy, clock, ids)

    def routes(transactions: PostgresTransactions) -> tuple[web.RouteDef, ...]:
        """Register the patient, scheduling, clinical and finance handlers once."""
        patients = PatientService(
            transactions=transactions,
            ids=ids,
            clock=clock,
            policy_for=_policy,
            allocate_patient_number=_number,
        )
        bookings = BookingService(
            transactions, clock, ids, policy=policy, resources_reader=_resources
        )
        scheduling = scheduling_routes(SchedulingHTTP(workflow=bookings), _schedule_route)
        return (
            *patient_routes(patients),
            *reference_routes(PostgresReferences(runtime)),
            *cast(tuple[web.RouteDef, ...], scheduling),
            *connected.routes(transactions),
        )

    def visible(actor: Principal, kind: str, entity: UUID) -> bool:
        """Recheck the current clinic, resource and grant before exposing a command or event."""
        patient = kind in {"PatientWorkflow.register", "PATIENT_REGISTERED"}
        booking = kind in {
            "BookingWorkflow.book",
            "BookingWorkflow.cancel",
            "BookingWorkflow.reschedule",
            "BookingWorkflow.check_in",
            "BookingWorkflow.complete",
            "APPOINTMENT_BOOKED",
            "APPOINTMENT_CANCELLED",
            "APPOINTMENT_RESCHEDULED",
            "PATIENT_CHECKED_IN",
        }
        if not (patient or booking):
            return connected.visible(actor, kind, entity)
        clinic = actor.clinic_id
        with runtime.session(clinic) as conn:
            assigned: frozenset[UUID] = frozenset()
            if patient:
                if PostgresPatientRepository(conn, clinic).get(clinic, entity) is None:
                    return False
                patient_id = entity
                permission = Permission.PATIENT_READ
            else:
                record = PostgresAppointmentRepository(conn).get(clinic, entity)
                if record is None:
                    return False
                patient_id = record.patient_id
                permission = Permission.APPOINTMENT_READ
                doctor = PostgresStaffRepository(conn, clinic).get_doctor(clinic, record.doctor_id)
                if doctor and doctor.active:
                    assigned = frozenset({doctor.staff_id})
            context = ResourceContext(
                clinic_id=clinic,
                patient_id=patient_id,
                assigned_staff_ids=assigned,
                available_fields=frozenset(),
            )
            try:
                PostgresAccessRepository(conn, clinic).load_policy(clinic).require(
                    actor, permission, context
                )
            except PermissionDeniedError:
                return False
        return True

    return FeatureAdapters(bind=repositories, identity=identity, routes=routes, visible=visible)


def adapters() -> FeatureAdapters:
    """Load development settings and require asymmetric hosted identity verification."""
    settings = load_server_settings(os.environ)
    runtime = database(settings)
    return compose(
        runtime, SupabaseIdentityProvider(db=runtime, settings=settings, algorithms=("ES256",))
    )
