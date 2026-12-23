"""M1 platform bridges for billing repositories and command digests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from clinic_management.application.contracts.commands import command_digest
from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.application.ports.visit_transaction import (
    ReceiptRepository,
    VisitTransaction,
)
from clinic_management.domain.shared.errors import ConflictError


class DigestFactory(Protocol):
    """Create the canonical platform command digest."""

    def __call__(
        self,
        operation: str,
        target: str,
        version: int | None,
        body: dict[str, object],
    ) -> bytes:
        """Return the platform-compatible SHA-256 request digest."""
        ...


class PlatformReceipt(Protocol):
    """Expose the shared receipt lock and persistence contract."""

    def lock_and_find(
        self,
        ctx: CommandContext,
        *,
        operation: str,
        digest: bytes,
    ) -> object | None:
        """Lock the command namespace and return an authorized replay."""
        ...


def canonical_digest(
    factory: DigestFactory,
    operation: str,
    target: UUID,
    version: int | None,
    body: dict[str, object],
) -> bytes:
    """Build the M1 command digest with an explicit target and version.

    Args:
        factory: M1 ``command_digest`` function supplied by platform composition.
        operation: Qualified workflow operation name.
        target: Route resource UUID.
        version: Expected invoice version, or None for an append-only draft.
        body: Validated normalized wire body.

    Returns:
        The canonical 32-byte request digest.
    """
    return factory(operation, str(target), version, body)


def shared_digest(
    operation: str,
    target: UUID,
    version: int | None,
    body: dict[str, object],
) -> bytes:
    """Build a digest with the platform contract without an injected callable."""
    return command_digest(operation, str(target), version, body)


def require_platform_receipt_code(error: ConflictError) -> ConflictError:
    """Normalize a legacy local conflict to M1's shared command conflict code."""
    if error.code != "IDEMPOTENCY_KEY_REUSED":
        return error
    return ConflictError(code="COMMAND_CONFLICT", message_key="command.key.conflict")


def find_receipt(
    receipts: ReceiptRepository, ctx: CommandContext, *, operation: str, digest: bytes
) -> CommandReceipt | None:
    """Use the platform lock and normalize legacy receipt conflicts at the billing boundary."""
    try:
        return receipts.lock_and_find(ctx, operation=operation, digest=digest)
    except ConflictError as error:
        normalized = require_platform_receipt_code(error)
        if normalized is error:
            raise
        raise normalized from error


def transaction_factory(
    transaction: Callable[[UUID], VisitTransaction],
) -> Callable[..., VisitTransaction]:
    """Adapt a positional platform transaction factory to the shared keyword port.

    Args:
        transaction: M1 factory accepting a clinic UUID.

    Returns:
        A keyword-compatible ``TransactionFactory`` callable.
    """

    def create(*, clinic_id: UUID) -> VisitTransaction:
        """Create one transaction for the requested clinic."""
        return transaction(clinic_id)

    return create
