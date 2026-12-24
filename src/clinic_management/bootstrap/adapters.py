"""Shared feature bundle with a stable identity under python -m."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from aiohttp import web

from clinic_management.api.platform import Resolver
from clinic_management.application.gateway import Visible
from clinic_management.infrastructure.persistence.transaction import Bind, PostgresTransactions


@dataclass(frozen=True)
class FeatureAdapters:
    """Provide factories bound to the same scoped transactions."""

    bind: Bind
    identity: Resolver
    visible: Visible
    routes: Callable[[PostgresTransactions], Iterable[web.RouteDef]]
