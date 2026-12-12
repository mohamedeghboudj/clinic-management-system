"""Author verification for transactions, scoped receipts and publication cursors."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import psycopg
import pytest

from clinic_management.application.contracts.visit import CommandContext, CommandReceipt
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.shared.errors import ConflictError, DependencyUnavailableError
from clinic_management.infrastructure.persistence.postgres import Database, database
from clinic_management.infrastructure.persistence.receipts import PostgresReceiptRepository
from clinic_management.infrastructure.persistence.transaction import (
    PostgresTransactions,
    Repositories,
)
from clinic_management.infrastructure.realtime.outbox import dispatch, read_batch, watermark


def actor() -> Principal:
    """Create an independent synthetic authenticated principal."""
    return Principal(
        account_id=uuid4(),
        membership_id=uuid4(),
        clinic_id=uuid4(),
        staff_id=None,
        patient_id=None,
        roles=frozenset(),
        auth_version=1,
    )


def test_leases_and_replay() -> None:
    """Reject mismatched contexts, changed payloads and saving before acquiring a key."""
    who = actor()
    ctx = CommandContext(principal=who, key=uuid4(), correlation_id=uuid4())
    receipt = CommandReceipt(
        key=ctx.key,
        operation="BillingWorkflow.pay",
        resource_id=uuid4(),
        resource_version=1,
        committed_at=datetime.now(UTC),
    )
    conn = MagicMock()
    repo = PostgresReceiptRepository(conn, who.clinic_id)
    digest = bytes(32)
    with pytest.raises(ValueError):
        repo.lookup(actor(), ctx.key)
    with pytest.raises(ValueError):
        repo.lock_and_find(ctx, operation=receipt.operation, digest=b"x")
    with pytest.raises(ValueError):
        repo.save(ctx, receipt, digest=digest)
    cursor = conn.execute.return_value
    cursor.fetchone.return_value = None
    assert repo.lock_and_find(ctx, operation=receipt.operation, digest=digest) is None
    repo.save(ctx, receipt, digest=digest)
    with pytest.raises(ValueError):
        repo.save(ctx, replace(receipt, key=uuid4()), digest=digest)
    cursor.fetchone.return_value = dict(
        command_key=ctx.key,
        operation=receipt.operation,
        result_id=receipt.resource_id,
        result_version=1,
        committed_at=receipt.committed_at,
        request_digest=digest,
    )
    assert repo.lock_and_find(ctx, operation=receipt.operation, digest=digest) == receipt
    with pytest.raises(ConflictError):
        repo.lock_and_find(ctx, operation="different", digest=digest)
    with pytest.raises(ConflictError):
        repo.lock_and_find(ctx, operation=receipt.operation, digest=b"y" * 32)


def test_transaction_lifetime() -> None:
    """All repositories see one connection and closed units cannot write again."""
    conn, bind = MagicMock(), Mock()
    who = actor()
    factory = PostgresTransactions(Database(lambda: conn), bind)
    with factory(clinic_id=who.clinic_id) as tx:
        bind.assert_called_once_with(conn, who.clinic_id)
        for name in Repositories.__dataclass_fields__:
            assert getattr(tx, name) is getattr(bind.return_value, name)
        row = Mock(clinic_id=who.clinic_id)
        tx.stage_audit(row)
        tx.stage_event(row)
        with pytest.raises(ValueError):
            tx.stage_audit(Mock())
        with pytest.raises(ValueError):
            tx.stage_event(Mock())
        tx.commit()
        with pytest.raises(RuntimeError):
            tx.commit()
    conn.commit.assert_called_once()
    conn.close.assert_called_once()
    with pytest.raises(RuntimeError):
        with tx:
            pytest.fail("Re-entry allowed")
    bind.side_effect = ValueError("bind")
    with pytest.raises(ValueError, match="bind"):
        with factory(clinic_id=who.clinic_id):
            pytest.fail("Broken adapter escaped")
    assert conn.close.call_count == 2


def test_database_limits_and_disconnected_driver() -> None:
    """Release admission slots after driver failures, rollback and saturation."""
    with pytest.raises(ValueError):
        Database(Mock(), capacity=0)
    connect = Mock(side_effect=psycopg.OperationalError())
    db = Database(connect, capacity=1, timeout=0.001)
    with pytest.raises(DependencyUnavailableError):
        with db.session():
            pytest.fail("Connection should fail")
    connect.side_effect = None
    with db.session():
        with pytest.raises(DependencyUnavailableError):
            with db.session():
                pytest.fail("Capacity exceeded")
    connect.return_value.close.assert_called_once()


def test_publication_queries() -> None:
    """Check bounded dispatch ownership, tenant cursors and metadata-only output."""
    conn = MagicMock()
    db = Database(lambda: conn)
    cursor = conn.execute.return_value
    cursor.fetchone.return_value = {"ok": False}
    assert dispatch(db) == 0
    cursor.fetchone.return_value = {"ok": True}
    cursor.fetchall.return_value = [{"lag": 0.1}] * 4
    assert dispatch(db) == 4
    clinic = uuid4()
    cursor.fetchone.return_value = {"last": 8}
    assert watermark(db, clinic) == 8
    cursor.fetchone.return_value = None
    with pytest.raises(RuntimeError):
        watermark(db, clinic)
    eid = uuid4()
    cursor.fetchall.return_value = [
        dict(
            publication=9,
            id=eid,
            event_type="PAYMENT_RECORDED",
            entity_id=uuid4(),
            entity_version=1,
        )
    ]
    result = read_batch(db, clinic, 8)
    assert result[0][0] == 9 and result[0][1].event_id == eid


@pytest.mark.parametrize("role", ["clinic_runtime", "clinic_dispatch"])
def test_only_scoped_driver_login(role: Literal["clinic_runtime", "clinic_dispatch"]) -> None:
    """Require explicitly scoped credentials for both server components."""
    settings = Mock(database_url="postgresql://fixture.invalid", connect_timeout_seconds=2)
    with patch("clinic_management.infrastructure.persistence.postgres.psycopg.connect") as connect:
        row = connect.return_value.execute.return_value.fetchone
        row.return_value = {"safe": False}
        with pytest.raises(DependencyUnavailableError):
            database(settings, role=role).connect()
        connect.return_value.close.assert_called_once()
        row.return_value = {"safe": True}
        assert database(settings, role=role).connect() == connect.return_value
