"""Actor-scoped receipt storage and serialized command replay."""

import json
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from psycopg.rows import DictRow

from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ConflictError
from clinic_management.infrastructure.persistence.postgres import Session

_RESULT_TYPES = {
    "PatientWorkflow.register": "patient",
    **{
        f"BookingWorkflow.{op}": "appointment"
        for op in ("book", "check_in", "reschedule", "cancel", "complete")
    },
    **{f"ClinicalWorkflow.{op}": "consultation" for op in ("start", "save_note", "finalize")},
    "ClinicalWorkflow.amend": "amendment",
    "ClinicalWorkflow.prescribe": "prescription",
    "BillingWorkflow.draft": "invoice",
    "BillingWorkflow.issue": "invoice",
    "BillingWorkflow.pay": "payment",
    "BillingWorkflow.reverse": "payment_reversal",
}


def command_digest(
    operation: str, target: str, version: int | None, body: dict[str, object]
) -> bytes:
    """Hash normalized wire fields after validation, independent of JSON object ordering."""
    canonical = json.dumps(
        [operation, target, version, body],
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(canonical).digest()


def receipt_from(row: DictRow) -> CommandReceipt:
    """Decode the metadata-only acknowledgment from a PostgreSQL row."""
    return CommandReceipt(
        key=row["command_key"],
        operation=row["operation"],
        resource_id=row["result_id"],
        resource_version=row["result_version"],
        committed_at=row["committed_at"],
    )


class PostgresReceiptRepository:
    """Use the business connection for both replay exclusion and receipt persistence."""

    def __init__(self, conn: Session, clinic_id: UUID) -> None:
        """Bind the adapter to the active tenant transaction."""
        self.conn = conn
        self.clinic_id = clinic_id
        self._held: tuple[UUID, UUID, str, bytes] | None = None

    def lookup(self, principal: Principal, key: UUID) -> DictRow | None:
        """Read a committed receipt for this actor inside the selected clinic."""
        if principal.clinic_id != self.clinic_id:
            raise ValueError("Transaction clinic mismatch")
        return self.conn.execute(
            "SELECT command_key,operation,request_digest,result_id,result_version,committed_at "
            "FROM clinic_app.command_receipt WHERE clinic_id=%s AND actor_id=%s AND command_key=%s",
            (self.clinic_id, principal.account_id, key),
        ).fetchone()

    def lock_and_find(
        self, ctx: CommandContext, *, operation: str, digest: bytes
    ) -> CommandReceipt | None:
        """Lock even absent keys until transaction end and reject changed payloads."""
        if len(digest) != 32 or ctx.principal.clinic_id != self.clinic_id:
            raise ValueError("Invalid receipt scope or digest")
        actor = ctx.principal.account_id
        lock = sha256(self.clinic_id.bytes + actor.bytes + ctx.key.bytes).digest()[:8]
        self.conn.execute("SELECT pg_advisory_xact_lock(%s)", (int.from_bytes(lock, signed=True),))
        row = self.lookup(ctx.principal, ctx.key)
        if row and (
            row["operation"] != operation or not compare_digest(row["request_digest"], digest)
        ):
            raise ConflictError(code="COMMAND_CONFLICT", message_key="command.key.conflict")
        self._held = (actor, ctx.key, operation, digest)
        return receipt_from(row) if row else None

    def save(self, ctx: CommandContext, receipt: CommandReceipt, *, digest: bytes) -> None:
        """Persist only the result of the locked actor, operation, digest and key."""
        if (
            ctx.principal.clinic_id != self.clinic_id
            or ctx.key != receipt.key
            or self._held != (ctx.principal.account_id, receipt.key, receipt.operation, digest)
        ):
            raise ValueError("Receipt does not match the held command")
        self.conn.execute(
            "INSERT INTO clinic_app.command_receipt "
            "(clinic_id,actor_id,command_key,operation,request_digest,result_type,result_id,"
            "result_version,committed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                self.clinic_id,
                ctx.principal.account_id,
                receipt.key,
                receipt.operation,
                digest,
                _RESULT_TYPES[receipt.operation],
                receipt.resource_id,
                receipt.resource_version,
                receipt.committed_at,
            ),
        )
