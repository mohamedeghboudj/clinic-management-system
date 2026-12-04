"""Small DB-API boundary for transaction-owned billing repositories."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from clinic_management.domain.shared.errors import (
    ConflictError,
    PersistenceError,
)
from clinic_management.infrastructure.persistence.postgres import Session


class DbCursor(Protocol):
    """Describe the cursor operations required by the billing adapters."""

    def execute(self, statement: str, parameters: tuple[object, ...] = ()) -> object:
        """Execute one parameterized statement on the active transaction."""
        ...

    def fetchone(self) -> object | None:
        """Return the next row, if one exists."""
        ...

    def fetchall(self) -> Sequence[object]:
        """Return all remaining rows from the current result."""
        ...

    @property
    def rowcount(self) -> int:
        """Return the driver-reported affected-row count."""
        ...

    def close(self) -> None:
        """Release this transaction-scoped cursor."""
        ...


class DbConnection(Protocol):
    """Describe a connection owned by the shared UnitOfWork."""

    def cursor(self) -> DbCursor:
        """Return a cursor bound to the caller's active transaction."""
        ...


DbConnectionLike = Session | DbConnection
Row = Mapping[str, object] | Sequence[object]


def _cursor(connection: DbConnectionLike) -> DbCursor:
    """Return a cursor for either the M1 session or a focused test double."""
    return connection.cursor()


def fetch_one(
    connection: DbConnectionLike,
    statement: str,
    parameters: tuple[object, ...] = (),
) -> object | None:
    """Execute a read and return one row without committing the transaction.

    Args:
        connection: Active connection supplied by the shared UnitOfWork.
        statement: Parameterized SQL statement.
        parameters: Values bound to positional placeholders.

    Returns:
        The first database row, or None when no row matched.

    Raises:
        ClinicError: A safe persistence or uniqueness error if the driver fails.
    """
    cursor = _cursor(connection)
    try:
        _execute(cursor, statement, parameters)
        return cursor.fetchone()
    finally:
        cursor.close()


def fetch_all(
    connection: DbConnectionLike,
    statement: str,
    parameters: tuple[object, ...] = (),
) -> Sequence[object]:
    """Execute a read and return all rows without committing the transaction.

    Args:
        connection: Active connection supplied by the shared UnitOfWork.
        statement: Parameterized SQL statement.
        parameters: Values bound to positional placeholders.

    Returns:
        All rows returned by the query.

    Raises:
        ClinicError: A safe persistence or uniqueness error if the driver fails.
    """
    cursor = _cursor(connection)
    try:
        _execute(cursor, statement, parameters)
        return cursor.fetchall()
    finally:
        cursor.close()


def execute(
    connection: DbConnectionLike,
    statement: str,
    parameters: tuple[object, ...] = (),
) -> int:
    """Execute a write and return its affected-row count.

    Args:
        connection: Active connection supplied by the shared UnitOfWork.
        statement: Parameterized SQL statement.
        parameters: Values bound to positional placeholders.

    Returns:
        The affected-row count reported by the driver.

    Raises:
        ClinicError: A safe persistence or uniqueness error if the driver fails.
    """
    cursor = _cursor(connection)
    try:
        _execute(cursor, statement, parameters)
        return cursor.rowcount
    finally:
        cursor.close()


def execute_returning(
    connection: DbConnectionLike,
    statement: str,
    parameters: tuple[object, ...] = (),
) -> object | None:
    """Execute a write with a RETURNING clause and return its first row.

    Args:
        connection: Active connection supplied by the shared UnitOfWork.
        statement: Parameterized SQL statement.
        parameters: Values bound to positional placeholders.

    Returns:
        The first returned row, or None when the driver returned no row.

    Raises:
        ClinicError: A safe persistence or uniqueness error if the driver fails.
    """
    cursor = _cursor(connection)
    try:
        _execute(cursor, statement, parameters)
        return cursor.fetchone()
    finally:
        cursor.close()


def _execute(cursor: DbCursor, statement: str, parameters: tuple[object, ...]) -> None:
    """Run a statement and translate driver failures to safe domain errors.

    Args:
        cursor: Active DB-API cursor.
        statement: Parameterized SQL statement.
        parameters: Values bound to positional placeholders.

    Raises:
        ClinicError: A safe persistence or uniqueness failure.
    """
    try:
        cursor.execute(statement, parameters)
    except Exception as exc:
        sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if sqlstate == "23505":
            raise ConflictError(
                code="CONFLICT",
                message_key="persistence.unique_conflict",
            ) from exc
        raise PersistenceError(
            code="PERSISTENCE_ERROR",
            message_key="persistence.operation_failed",
        ) from exc


def row_value(row: object, *, key: str, index: int) -> object:
    """Read a named or positional database column from a driver row.

    Args:
        row: Mapping row or positional sequence returned by the driver.
        key: Column name for mapping-style rows.
        index: Zero-based column index for tuple-style rows.

    Returns:
        The selected column value.

    Raises:
        PersistenceError: If the row shape does not contain the column.
    """
    if isinstance(row, Mapping):
        try:
            return row[key]
        except KeyError as exc:
            raise PersistenceError(
                code="PERSISTENCE_ERROR",
                message_key="persistence.row.invalid",
            ) from exc
    if isinstance(row, Sequence) and not isinstance(row, (str, bytes, bytearray)):
        try:
            return row[index]
        except IndexError as exc:
            raise PersistenceError(
                code="PERSISTENCE_ERROR",
                message_key="persistence.row.invalid",
            ) from exc
    raise PersistenceError(code="PERSISTENCE_ERROR", message_key="persistence.row.invalid")
