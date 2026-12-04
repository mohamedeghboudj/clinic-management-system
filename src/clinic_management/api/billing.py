"""Framework-neutral HTTP adapter for the connected billing routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

from aiohttp import web

from clinic_management.api.platform import CORRELATION, PRINCIPAL
from clinic_management.application.contracts.billing import InvoiceSummary
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.visit import BillingWorkflow
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.billing.balance import BalanceSummary
from clinic_management.domain.billing.enums import PaymentMethod
from clinic_management.domain.shared.errors import (
    AuthenticationError,
    ClinicError,
    ConcurrencyError,
    ConfigurationError,
    ConflictError,
    DependencyUnavailableError,
    InvalidTransitionError,
    NotFoundError,
    PermissionDeniedError,
    PersistenceError,
    ValidationError,
)
from clinic_management.domain.shared.money import Money

JsonObject = dict[str, object]


class CommandStatusReader(Protocol):
    """Read a committed command receipt for an authorized principal."""

    def command_status(self, principal: Principal, key: UUID) -> CommandReceipt | None:
        """Return the committed receipt visible to the principal, if any."""
        ...


class IdentifierGenerator(Protocol):
    """Generate server-side correlation identifiers."""

    def new_id(self) -> UUID:
        """Return a new UUID."""
        ...


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """Represent a safe framework-neutral HTTP response."""

    status: int
    body: JsonObject
    headers: Mapping[str, str]


class BillingApi:
    """Dispatch authenticated billing requests to the shared workflow port.

    The identity provider and server composition root remain outside this
    adapter. The caller supplies a server-resolved ``Principal``; request JSON
    cannot replace it.
    """

    def __init__(
        self,
        workflow: BillingWorkflow,
        command_status: CommandStatusReader | None,
        identifiers: IdentifierGenerator,
    ) -> None:
        """Bind the adapter to workflow, command-status and UUID ports.

        Args:
            workflow: Concrete billing workflow implementation.
            command_status: Authorized command receipt lookup.
            identifiers: Server-side correlation ID generator.
        """
        self._workflow = workflow
        self._command_status = command_status
        self._identifiers = identifiers

    def handle(
        self,
        method: str,
        path: str,
        *,
        principal: Principal | None,
        headers: Mapping[str, str],
        body: object | None = None,
        correlation_id: UUID | None = None,
    ) -> ApiResponse:
        """Handle one billing route without trusting client identity fields.

        Args:
            method: HTTP method.
            path: Request path, including the ``/api/v1`` prefix.
            principal: Identity-provider result, or None when authentication failed.
            headers: Transport headers supplied by the server adapter.
            body: Decoded JSON object for mutation routes.
            correlation_id: Correlation UUID created by the shared platform boundary,
                or None for framework-neutral callers.

        Returns:
            A response with a stable status, safe JSON body and correlation header.
        """
        correlation_id = correlation_id or self._identifiers.new_id()
        try:
            principal, key = self._authorize_request(
                principal,
                headers,
                mutation=method.upper() == "POST",
                versioned=method.upper() == "POST" and self._is_versioned_route(path),
            )
            return self._dispatch(
                method.upper(),
                urlsplit(path).path,
                principal,
                key,
                correlation_id,
                headers,
                body,
            )
        except ClinicError as exc:
            return self._error(exc, correlation_id)
        except Exception:  # noqa: BLE001 — never expose unexpected adapter details
            return self._error(
                ConfigurationError(
                    code="UNEXPECTED_FAILURE",
                    message_key="api.unexpected_failure",
                ),
                correlation_id,
            )

    def command_response(self, response: ApiResponse) -> web.Response:
        """Encode a neutral response for an aiohttp route adapter."""
        return web.json_response(response.body, status=response.status, headers=response.headers)

    def command_route(self) -> Callable[[web.Request], Awaitable[web.Response]]:
        """Create an M1 route handler for a billing command path."""

        async def handler(request: web.Request) -> web.Response:
            """Decode and dispatch one authenticated command request."""
            try:
                payload = await request.json()
            except ValueError, UnicodeDecodeError:
                response = self._error(
                    ValidationError(code="INVALID_VALUE", message_key="api.body.invalid"),
                    request[CORRELATION],
                )
            else:
                response = self.handle(
                    request.method,
                    request.path,
                    principal=request[PRINCIPAL],
                    headers=request.headers,
                    body=payload,
                    correlation_id=request[CORRELATION],
                )
            return self.command_response(response)

        return handler

    def query_route(self) -> Callable[[web.Request], Awaitable[web.Response]]:
        """Create an M1 route handler for an authenticated billing read."""

        async def handler(request: web.Request) -> web.Response:
            """Dispatch one authenticated billing read request."""
            response = self.handle(
                request.method,
                request.path,
                principal=request[PRINCIPAL],
                headers=request.headers,
                correlation_id=request[CORRELATION],
            )
            return self.command_response(response)

        return handler

    def _dispatch(  # noqa: C901
        self,
        method: str,
        path: str,
        principal: Principal,
        key: UUID | None,
        correlation_id: UUID,
        headers: Mapping[str, str],
        body: object | None,
    ) -> ApiResponse:
        """Route a validated request to one billing workflow operation."""
        segments = tuple(part for part in path.split("/") if part)
        if len(segments) < 2 or segments[:2] != ("api", "v1"):
            raise NotFoundError(code="NOT_FOUND", message_key="api.route.not_found")
        route = segments[2:]
        if method == "POST" and route == ("invoices",):
            ctx = _context(principal, key, correlation_id)
            values = _body(body, {"patient_id", "consultation_id", "service_ids"})
            receipt = self._workflow.draft(
                ctx,
                patient_id=_uuid(values["patient_id"], "invoice.patient.invalid"),
                consultation_id=_uuid(values["consultation_id"], "invoice.consultation.invalid"),
                service_ids=_uuid_tuple(values["service_ids"], "invoice.services.invalid"),
            )
            return self._ok(_encode_receipt(receipt), correlation_id)
        if method == "POST" and len(route) == 3 and route[0] == "invoices" and route[2] == "issue":
            ctx = _context(principal, key, correlation_id)
            values = _body(body, {"due_on"})
            receipt = self._workflow.issue(
                ctx,
                invoice_id=_uuid(route[1], "invoice.id.invalid"),
                expected_version=_if_match(headers),
                due_on=_date(values["due_on"], "invoice.due_on.invalid"),
            )
            return self._ok(_encode_receipt(receipt), correlation_id)
        if (
            method == "POST"
            and len(route) == 3
            and route[0] == "invoices"
            and route[2] == "payments"
        ):
            ctx = _context(principal, key, correlation_id)
            values = _body(body, {"amount", "method"})
            receipt = self._workflow.pay(
                ctx,
                invoice_id=_uuid(route[1], "invoice.id.invalid"),
                amount=_money(values["amount"]),
                method=_method(values["method"]),
                expected_version=_if_match(headers),
            )
            return self._ok(_encode_receipt(receipt), correlation_id)
        if (
            method == "POST"
            and len(route) == 3
            and route[0] == "payments"
            and route[2] == "reversals"
        ):
            ctx = _context(principal, key, correlation_id)
            values = _body(body, {"amount", "reason"})
            receipt = self._workflow.reverse(
                ctx,
                payment_id=_uuid(route[1], "payment.id.invalid"),
                amount=_money(values["amount"]),
                reason=_text(values["reason"], "reversal.reason.invalid"),
                expected_version=_if_match(headers),
            )
            return self._ok(_encode_receipt(receipt), correlation_id)
        if method == "GET" and len(route) == 2 and route[0] == "invoices":
            invoice_id = _uuid(route[1], "invoice.id.invalid")
            summary = self._workflow.summary(principal, invoice_id=invoice_id)
            return self._ok(_encode_summary(summary), correlation_id)
        if method == "GET" and len(route) == 3 and route[0] == "invoices" and route[2] == "balance":
            invoice_id = _uuid(route[1], "invoice.id.invalid")
            balance = self._workflow.balance(principal, invoice_id=invoice_id)
            return self._ok(_encode_balance(balance), correlation_id)
        if method == "GET" and len(route) == 2 and route[0] == "commands":
            if self._command_status is None:
                raise DependencyUnavailableError(
                    code="DEPENDENCY_UNAVAILABLE", message_key="command.status.unavailable"
                )
            command = self._command_status.command_status(
                principal,
                _uuid(route[1], "command.key.invalid"),
            )
            if command is None:
                raise NotFoundError(code="NOT_FOUND", message_key="command.not_found")
            return self._ok(_encode_receipt(command), correlation_id)
        raise NotFoundError(code="NOT_FOUND", message_key="api.route.not_found")

    def _authorize_request(
        self,
        principal: Principal | None,
        headers: Mapping[str, str],
        *,
        mutation: bool,
        versioned: bool,
    ) -> tuple[Principal, UUID | None]:
        """Validate transport identity and mutation headers."""
        if principal is None:
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        authorization = _header(headers, "authorization")
        if not authorization.startswith("Bearer ") or not authorization[7:].strip():
            raise AuthenticationError(code="UNAUTHENTICATED", message_key="auth.required")
        clinic_id = _uuid(_header(headers, "x-clinic-id"), "clinic.header.invalid")
        if clinic_id != principal.clinic_id:
            raise PermissionDeniedError(code="ACCESS_DENIED", message_key="access.clinic_denied")
        key = (
            _uuid(_header(headers, "idempotency-key"), "command.key.invalid") if mutation else None
        )
        if versioned:
            _if_match(headers)
        return principal, key

    @staticmethod
    def _is_versioned_route(path: str) -> bool:
        """Return whether a POST billing route carries an invoice version."""
        route = tuple(part for part in urlsplit(path).path.split("/") if part)
        if len(route) != 5 or route[:2] != ("api", "v1"):
            return False
        return (route[2], route[4]) in {
            ("invoices", "issue"),
            ("invoices", "payments"),
            ("payments", "reversals"),
        }

    def _ok(self, body: JsonObject, correlation_id: UUID) -> ApiResponse:
        """Build a successful response with correlation metadata."""
        return ApiResponse(
            status=200,
            body=body,
            headers={"X-Correlation-ID": str(correlation_id)},
        )

    def _error(self, error: ClinicError, correlation_id: UUID) -> ApiResponse:
        """Map a safe domain failure to the transport error contract."""
        return ApiResponse(
            status=_error_status(error),
            body={
                "code": error.code,
                "message_key": error.message_key,
                "correlation_id": str(correlation_id),
            },
            headers={"X-Correlation-ID": str(correlation_id)},
        )


def _context(principal: Principal, key: UUID | None, correlation_id: UUID) -> CommandContext:
    """Build a command context after required headers have been validated."""
    if key is None:
        raise ValidationError(code="INVALID_VALUE", message_key="command.key.invalid")
    return CommandContext(principal=principal, key=key, correlation_id=correlation_id)


def _body(value: object | None, allowed: set[str]) -> Mapping[str, object]:
    """Validate an exact JSON object field set."""
    if not isinstance(value, Mapping) or set(value) != allowed:
        raise ValidationError(code="INVALID_VALUE", message_key="api.body.invalid")
    return value


def _header(headers: Mapping[str, str], name: str) -> str:
    """Read a required case-insensitive header."""
    for key, value in headers.items():
        if key.lower() == name:
            if not isinstance(value, str) or not value.strip():
                break
            return value.strip()
    message_key = f"api.header.{name.replace('-', '_')}.missing"
    raise ValidationError(code="INVALID_VALUE", message_key=message_key)


def _if_match(headers: Mapping[str, str]) -> int:
    """Parse the quoted optimistic version header."""
    value = _header(headers, "if-match")
    if len(value) < 3 or value[0] != '"' or value[-1] != '"':
        raise ValidationError(code="INVALID_VALUE", message_key="api.header.if_match.invalid")
    try:
        parsed = int(value[1:-1])
    except ValueError as exc:
        raise ValidationError(
            code="INVALID_VALUE", message_key="api.header.if_match.invalid"
        ) from exc
    if parsed < 0:
        raise ValidationError(code="INVALID_VALUE", message_key="api.header.if_match.invalid")
    return parsed


def _uuid(value: object, message_key: str) -> UUID:
    """Parse a canonical UUID transport value."""
    if not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    try:
        return UUID(value)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key) from exc


def _uuid_tuple(value: object, message_key: str) -> tuple[UUID, ...]:
    """Parse an ordered UUID array from JSON."""
    if not isinstance(value, (list, tuple)):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return tuple(_uuid(item, message_key) for item in value)


def _date(value: object, message_key: str) -> date:
    """Parse an ISO calendar date."""
    if not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key=message_key) from exc


def _text(value: object, message_key: str) -> str:
    """Validate a non-empty text field."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(code="INVALID_VALUE", message_key=message_key)
    return value


def _money(value: object) -> Money:
    """Decode the frozen Money wire object without accepting floats."""
    if not isinstance(value, Mapping) or set(value) != {"amount", "currency"}:
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid")
    amount = value["amount"]
    if not isinstance(amount, str):
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid")
    try:
        decimal_amount = Decimal(amount)
    except ArithmeticError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="money.invalid") from exc
    return Money(amount=decimal_amount, currency=_text(value["currency"], "money.currency.invalid"))


def _method(value: object) -> PaymentMethod:
    """Decode a supported payment method."""
    if not isinstance(value, str):
        raise ValidationError(code="INVALID_VALUE", message_key="payment.method.invalid")
    try:
        return PaymentMethod(value)
    except ValueError as exc:
        raise ValidationError(code="INVALID_VALUE", message_key="payment.method.invalid") from exc


def _encode_money(value: Money) -> JsonObject:
    """Encode Money as an exact decimal string and currency."""
    return {"amount": format(value.amount, "f"), "currency": value.currency}


def _encode_receipt(value: CommandReceipt) -> JsonObject:
    """Encode a command receipt using the frozen wire field names."""
    return {
        "key": str(value.key),
        "operation": value.operation,
        "resource_id": str(value.resource_id),
        "resource_version": value.resource_version,
        "committed_at": value.committed_at.isoformat(),
    }


def _encode_balance(value: BalanceSummary) -> JsonObject:
    """Encode a balance projection without internal ledger records."""
    return {
        "invoice_id": str(value.invoice_id),
        "total": _encode_money(value.total),
        "net_paid": _encode_money(value.net_paid),
        "outstanding": _encode_money(value.outstanding),
        "settlement": value.settlement.value,
    }


def _encode_summary(value: InvoiceSummary) -> JsonObject:
    """Encode an invoice summary using the public DTO fields."""
    return {
        "invoice_id": str(value.invoice_id),
        "patient_id": str(value.patient_id),
        "number": value.number,
        "status": value.status.value,
        "total": _encode_money(value.total),
        "outstanding": _encode_money(value.outstanding),
        "due_on": value.due_on.isoformat() if value.due_on is not None else None,
        "version": value.version,
    }


def _error_status(error: ClinicError) -> int:
    """Map domain error categories to the frozen transport statuses."""
    if isinstance(error, AuthenticationError):
        return 401
    if isinstance(error, PermissionDeniedError):
        return 403
    if isinstance(error, NotFoundError):
        return 404
    if isinstance(error, (ConflictError, ConcurrencyError, InvalidTransitionError)):
        return 409
    if isinstance(error, (DependencyUnavailableError, PersistenceError)):
        return 503
    if isinstance(error, ValidationError):
        return 422
    return 500
