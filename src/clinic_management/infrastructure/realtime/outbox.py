"""Durable ordered invalidations shared by every API process."""

from collections.abc import Callable
from uuid import UUID

from clinic_management.application.contracts.visit import ChangeHint
from clinic_management.infrastructure.persistence.postgres import Database


def dispatch(db: Database, *, observe_lag: Callable[[float], None] = lambda seconds: None) -> int:
    """Publish up to 100 committed rows under a transaction-scoped sequencer lock.

    Readers advance by publication number. Serializing assignment through commit
    prevents a slower publishing transaction appearing behind a reader's cursor.
    """
    with db.session() as conn:
        locked = conn.execute("SELECT pg_try_advisory_xact_lock(481516, 2342) AS ok").fetchone()
        if not locked or not locked["ok"]:
            return 0
        changed = conn.execute(
            "WITH pending AS (SELECT clinic_id,id FROM clinic_app.outbox_event "
            "WHERE delivered_at IS NULL ORDER BY occurred_at,id LIMIT 100 FOR UPDATE) "
            "UPDATE clinic_app.outbox_event e "
            "SET publication=nextval('clinic_app.publication_seq'),"
            "delivered_at=clock_timestamp(),attempts=e.attempts+1 FROM pending p "
            "WHERE (e.clinic_id,e.id)=(p.clinic_id,p.id) "
            "RETURNING extract(epoch FROM e.delivered_at-e.occurred_at) AS lag"
        ).fetchall()
        conn.commit()
        for row in changed:
            observe_lag(max(0.0, float(row["lag"])))
        return len(changed)


def watermark(db: Database, clinic: UUID) -> int:
    """Capture the subscription boundary before the desktop reloads its visible views."""
    with db.session(clinic) as conn:
        row = conn.execute(
            "SELECT coalesce(max(publication),0) AS last FROM clinic_app.outbox_event "
            "WHERE clinic_id=%s",
            (clinic,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Missing publication watermark")
        return int(row["last"])


def read_batch(db: Database, clinic: UUID, after: int) -> list[tuple[int, ChangeHint]]:
    """Read only committed published metadata, explicitly scoped and bounded."""
    with db.session(clinic) as conn:
        rows = conn.execute(
            "SELECT publication,id,event_type,entity_id,entity_version "
            "FROM clinic_app.outbox_event "
            "WHERE clinic_id=%s AND publication>%s ORDER BY publication LIMIT 100",
            (clinic, after),
        ).fetchall()
    return [
        (
            row["publication"],
            ChangeHint(
                event_id=row["id"],
                event_type=row["event_type"],
                entity_id=row["entity_id"],
                entity_version=row["entity_version"],
            ),
        )
        for row in rows
    ]
