"""Structural PostgreSQL session protocol, error translation and keyset cursor helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NoReturn, Protocol
from uuid import UUID

from clinic_management.application.clinical.codec import (
    decode_scoped_cursor,
    encode_scoped_cursor,
)
from clinic_management.domain.shared.errors import (
    ConflictError,
    DependencyUnavailableError,
    NotFoundError,
    PersistenceError,
    ValidationError,
)


class SqlCursor(Protocol):
    """Describe the cursor subset exposed by psycopg and compatible test doubles."""

    @property
    def rowcount(self) -> int:
        """Return affected row count for the executed statement."""
        ...

    def fetchone(self) -> Mapping[str, Any] | None:
        """Return the next row mapping, or None when exhausted."""
        ...

    def fetchall(self) -> Sequence[Mapping[str, Any]]:
        """Return all remaining row mappings."""
        ...


class SqlSession(Protocol):
    """Describe the transaction-scoped SQL connection protocol without driver coupling."""

    def execute(self, query: str, params: Sequence[Any] = ()) -> SqlCursor:
        """Execute a parameterized SQL statement on the active transaction connection.

        Args:
            query: Parameterized SQL statement using ``%s`` placeholders.
            params: Ordered SQL bind parameters.

        Returns:
            Cursor exposing affected count and dict-like row accessors.
        """
        ...


def extract_sqlstate(exc: BaseException) -> str | None:
    """Inspect a driver exception or its explicit cause for a PostgreSQL SQLSTATE code.

    Args:
        exc: Caught persistence exception.

    Returns:
        Five-character SQLSTATE code when present, otherwise None.
    """
    direct = getattr(exc, "sqlstate", None)
    if isinstance(direct, str):
        return direct
    cause = exc.__cause__
    if cause is not None:
        nested = getattr(cause, "sqlstate", None)
        if isinstance(nested, str):
            return nested
    return None


def raise_mapped_db_error(
    exc: BaseException,
    *,
    conflict_key: str = "command.conflict",
    not_found_key: str = "clinical.record.not_found",
) -> NoReturn:
    """Translate PostgreSQL driver failures into safe domain errors without leaking row values.

    Args:
        exc: Original database driver exception.
        conflict_key: Message key for unique/exclusion/serialization conflicts.
        not_found_key: Message key for missing foreign-key references.

    Raises:
        ConflictError: For SQLSTATE unique, exclusion or serialization conflicts.
        NotFoundError: For foreign-key target absence.
        ValidationError: For check constraint or data representation failures.
        DependencyUnavailableError: For connection or transient shutdown failures.
        PersistenceError: For any other persistence error, preserving the chain cleanly.
    """
    code = extract_sqlstate(exc)
    if code in {"23505", "23P01", "40001", "40P01"}:
        raise ConflictError(code="CONFLICT", message_key=conflict_key) from exc
    if code == "23503":
        raise NotFoundError(code="NOT_FOUND", message_key=not_found_key) from exc
    if code in {"23514", "22P02", "22003"}:
        raise ValidationError(
            code="INVALID_VALUE",
            message_key="clinical.persistence.invalid",
        ) from exc
    if code in {"57P03", "08000", "08003", "08006"}:
        raise DependencyUnavailableError(
            code="DEPENDENCY_UNAVAILABLE",
            message_key="db.unavailable",
        ) from exc
    raise PersistenceError(
        code="PERSISTENCE_FAILURE",
        message_key="clinical.persistence.failed",
    ) from exc


def as_uuid(value: object) -> UUID:
    """Normalize a UUID or canonical string column into a ``UUID``.

    Args:
        value: Value read from a database row.

    Returns:
        Parsed ``UUID`` instance.

    Raises:
        PersistenceError: If the database value is neither UUID nor valid UUID string.
    """
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as exc:
            raise PersistenceError(
                code="PERSISTENCE_FAILURE",
                message_key="clinical.persistence.corrupt_id",
            ) from exc
    raise PersistenceError(
        code="PERSISTENCE_FAILURE",
        message_key="clinical.persistence.corrupt_id",
    )


def as_utc(value: object) -> datetime:
    """Normalize a database timestamp into an aware UTC ``datetime``.

    Args:
        value: Timestamp value returned by psycopg or SQL adapter.

    Returns:
        Timezone-aware UTC ``datetime``.

    Raises:
        PersistenceError: If the timestamp is invalid or naive.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC)
    raise PersistenceError(
        code="PERSISTENCE_FAILURE",
        message_key="clinical.persistence.corrupt_timestamp",
    )


def encode_cursor(payload: Mapping[str, str]) -> str:
    """Encode stable sort-key cursor data as ASCII URL-safe base64 without padding.

    Args:
        payload: Canonical cursor dictionary bound to query scope and sort fields.

    Returns:
        Opaque ASCII cursor string within paging limits.
    """
    return encode_scoped_cursor(payload)


def decode_cursor(
    cursor: str,
    *,
    required_keys: frozenset[str],
    expected_scope: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Decode and validate a previously issued keyset pagination cursor.

    Args:
        cursor: Client-supplied ASCII cursor token.
        required_keys: Exact cursor keys expected by the target query.
        expected_scope: Optional expected query, clinic and filter bindings.

    Returns:
        Validated string cursor fields.

    Raises:
        ValidationError: If the token is malformed, corrupted or mismatched.
    """
    return decode_scoped_cursor(cursor, required_keys=required_keys, expected_scope=expected_scope)
