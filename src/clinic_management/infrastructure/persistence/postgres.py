"""Bounded PostgreSQL sessions for the trusted API and the delivery worker."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore
from time import monotonic
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import DictRow, dict_row

from clinic_management.config.server import ServerSettings
from clinic_management.domain.shared.errors import DependencyUnavailableError

type Session = psycopg.Connection[DictRow]
type Connect = Callable[[], Session]


class Database:
    """Limit concurrent requests before acquiring a remote database connection."""

    def __init__(
        self,
        connect: Connect,
        *,
        capacity: int = 12,
        timeout: float = 5,
        observe_wait: Callable[[float], None] = lambda seconds: None,
    ) -> None:
        """Inject the driver connection factory and bounded admission settings."""
        if capacity < 1 or timeout <= 0:
            raise ValueError("Invalid connection limits")
        self.connect = connect
        self.slots = BoundedSemaphore(capacity)
        self.timeout = timeout
        self.observe_wait = observe_wait

    @contextmanager
    def session(self, clinic_id: UUID | None = None) -> Iterator[Session]:
        """Close each lease and roll back unfinished work, including exceptional exits."""
        start = monotonic()
        if not self.slots.acquire(timeout=self.timeout):
            raise DependencyUnavailableError(code="DEPENDENCY_UNAVAILABLE", message_key="db.busy")
        try:
            self.observe_wait(monotonic() - start)
            conn = self.connect()
            try:
                conn.execute("SET LOCAL statement_timeout = '8s'")
                conn.execute("SET LOCAL lock_timeout = '3s'")
                if clinic_id is not None:
                    conn.execute("SELECT set_config('clinic.tenant', %s, true)", (str(clinic_id),))
                yield conn
            finally:
                conn.close()
        except psycopg.OperationalError as error:
            raise DependencyUnavailableError(
                code="DEPENDENCY_UNAVAILABLE", message_key="db.unavailable"
            ) from error
        finally:
            self.slots.release()


def database(
    settings: ServerSettings,
    *,
    role: Literal["clinic_runtime", "clinic_dispatch"] = "clinic_runtime",
) -> Database:
    """Open TLS-verified sessions through the configured server-side login."""

    def connect() -> Session:
        """Connect to managed PostgreSQL without logging connection details."""
        conn = psycopg.connect(
            settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1),
            connect_timeout=max(2, int(settings.connect_timeout_seconds)),
            row_factory=dict_row,
            prepare_threshold=None,
        )

        try:
            row = conn.execute(
                "SELECT pg_has_role(current_user,%s,'USAGE') AND NOT rolsuper AND NOT rolbypassrls "
                "AND NOT rolcreaterole "
                "AND NOT has_schema_privilege(current_user,'clinic_app','CREATE') "
                "AND NOT pg_has_role(current_user,%s,'USAGE') AS safe "
                "FROM pg_roles WHERE rolname=current_user",
                (role, "clinic_dispatch" if role == "clinic_runtime" else "clinic_runtime"),
            ).fetchone()
            if not row or not row["safe"]:
                raise DependencyUnavailableError(
                    code="DEPENDENCY_UNAVAILABLE", message_key="db.role"
                )
        except BaseException:
            conn.close()
            raise
        return conn

    return Database(connect)
