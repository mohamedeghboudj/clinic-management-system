"""M1 aiohttp feature routes for billing commands and projections."""

from __future__ import annotations

from aiohttp import web

from clinic_management.api.billing import BillingApi
from clinic_management.api.platform import PREFIX


def routes(api: BillingApi) -> tuple[web.RouteDef, ...]:
    """Return billing routes for M1 ``FeatureAdapters.routes`` composition."""
    return (
        web.post(PREFIX + "/invoices", api.command_route()),
        web.post(PREFIX + "/invoices/{invoice_id}/issue", api.command_route()),
        web.post(PREFIX + "/invoices/{invoice_id}/payments", api.command_route()),
        web.post(PREFIX + "/payments/{payment_id}/reversals", api.command_route()),
        web.get(PREFIX + "/invoices/{invoice_id}/balance", api.query_route()),
        web.get(PREFIX + "/invoices/{invoice_id}", api.query_route()),
    )
