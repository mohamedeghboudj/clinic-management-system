"""Compose the merged M4 clinical and M5 billing feature adapters."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from aiohttp import web

from clinic_management.api.billing import BillingApi
from clinic_management.api.billing_routes import routes as billing_routes
from clinic_management.api.clinical_routes import clinical_aiohttp_routes
from clinic_management.api.platform import Resolver
from clinic_management.application.billing.visibility import BILLING_OPERATIONS, BillingVisibility
from clinic_management.application.billing.workflow import BillingWorkflowService
from clinic_management.application.clinical import ClinicalService
from clinic_management.application.ports.clock import Clock
from clinic_management.application.ports.identity import IdGenerator
from clinic_management.bootstrap.serve import FeatureAdapters
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.infrastructure.persistence.clinical_catalog import (
    postgres_patient_assigned_staff,
)
from clinic_management.infrastructure.persistence.integration import (
    bind_clinical_billing_repositories,
)
from clinic_management.infrastructure.persistence.transaction import Bind, PostgresTransactions


class ConnectedFeatures:
    """Own the shared M4/M5 workflow instances and route composition closure."""

    def __init__(
        self,
        peer_bind: Bind,
        identity: Resolver,
        policy: AccessPolicy,
        clock: Clock,
        identifiers: IdGenerator,
    ) -> None:
        """Prepare adapters without acquiring a database connection or starting I/O."""
        self._bind = bind_clinical_billing_repositories(peer_bind)
        self._identity = identity
        self._policy = policy
        self._clock = clock
        self._identifiers = identifiers
        self._clinical: ClinicalService | None = None
        self._billing: BillingVisibility | None = None

    def adapters(self) -> FeatureAdapters:
        """Return the M1 adapter bundle consumed by ``bootstrap.serve.application``."""
        return FeatureAdapters(
            bind=self._bind,
            identity=self._identity,
            visible=self.visible,
            routes=self.routes,
        )

    def routes(self, transactions: PostgresTransactions) -> tuple[web.RouteDef, ...]:
        """Build clinical and billing routes over one transaction factory."""
        clinical = ClinicalService(
            transactions,
            clock=self._clock,
            ids=self._identifiers,
            policy=self._policy,
            assigned_staff=postgres_patient_assigned_staff,
        )
        billing = BillingWorkflowService(
            transactions,
            self._policy,
            self._clock,
            self._identifiers,
        )
        self._clinical = clinical
        self._billing = BillingVisibility(transactions, self._policy)
        billing_api = BillingApi(billing, command_status=None, identifiers=self._identifiers)
        clinical_routes = cast("tuple[web.RouteDef, ...]", tuple(clinical_aiohttp_routes(clinical)))
        return clinical_routes + billing_routes(billing_api)

    def visible(self, principal: Principal, operation_or_event: str, entity_id: UUID) -> bool:
        """Route receipt and event authorization to the feature owning the record."""
        if operation_or_event in BILLING_OPERATIONS:
            return self._billing is not None and self._billing.is_visible(
                principal, operation_or_event, entity_id
            )
        clinical = self._clinical
        if clinical is None:
            return False
        return clinical.is_visible(principal, operation_or_event, entity_id)


def compose_connected_features(
    peer_bind: Bind,
    identity: Resolver,
    policy: AccessPolicy,
    clock: Clock,
    identifiers: IdGenerator,
) -> FeatureAdapters:
    """Create the M1 adapter bundle for the merged M4/M5 connected visit.

    Args:
        peer_bind: Complete binder for repositories outside M4 and M5.
        identity: Already-reviewed identity resolver supplied by M2/platform wiring.
        policy: Explicit authorization policy for the composed workflows.
        clock: Authoritative UTC clock shared by both workflows.
        identifiers: UUID generator shared by commands and side effects.

    Returns:
        A lazy adapter bundle that does not connect to PostgreSQL until the
        platform application invokes its transaction or route factories.
    """
    return ConnectedFeatures(peer_bind, identity, policy, clock, identifiers).adapters()
