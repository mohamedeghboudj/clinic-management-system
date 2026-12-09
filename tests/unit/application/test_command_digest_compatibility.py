"""Deterministic compatibility vectors for the shared M4/M5 command digest."""

from __future__ import annotations

import hashlib
import json

import pytest

from clinic_management.application.clinical.codec import clinical_command_digest
from clinic_management.application.contracts.commands import command_digest


@pytest.mark.parametrize(
    ("operation", "target", "version", "body", "expected"),
    (
        (
            "ClinicalWorkflow.save_note",
            "consultation-α",
            2,
            {"content": "é漢字", "nullable": None},
            bytes.fromhex(
                "f9 bf d0 b8 29 7c 27 b7 "
                "df dd c9 28 6d e8 a1 dc "
                "02 49 fa 19 d8 65 a4 d2 "
                "2c 90 9e 25 d8 95 54 35"
            ),
        ),
        (
            "BillingWorkflow.pay",
            "550e8400-e29b-41d4-a716-446655440000",
            1,
            {
                "amount": {"amount": "1000.00", "currency": "DZD"},
                "items": ["first", "second"],
            },
            bytes.fromhex(
                "c9 b0 54 98 7c 54 29 eb "
                "ea 42 42 8b d9 a9 c0 55 "
                "cb 7e d7 f2 5f c4 d7 5e "
                "74 b0 ec 21 50 ad 2c e3"
            ),
        ),
        (
            "BillingWorkflow.pay",
            "550e8400-e29b-41d4-a716-446655440000",
            None,
            {"currency": "DZD", "amount": "400.00"},
            bytes.fromhex(
                "b4 28 10 31 25 c2 2c ca "
                "39 2e 7e 8d e4 22 2c b0 "
                "7a e8 b2 2f ec c9 d9 c3 "
                "b8 72 ba d0 09 58 c7 cb"
            ),
        ),
    ),
)
def test_shared_and_clinical_digest_match_published_vectors(
    operation: str,
    target: str,
    version: int | None,
    body: dict[str, object],
    expected: bytes,
) -> None:
    """Canonical bytes cover Unicode, nulls, arrays, UUIDs and Decimal strings."""
    preimage = json.dumps(
        [operation, target, version, body],
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert hashlib.sha256(preimage).digest() == expected
    assert command_digest(operation, target, version, body) == expected
    assert clinical_command_digest(operation, target, version, body) == expected


def test_digest_is_independent_of_mapping_order_but_sensitive_to_identity_fields() -> None:
    """Dictionary order is canonical while operation, target and version remain semantic."""
    body_a = {"b": ["first", "second"], "a": {"amount": "400.00"}}
    body_b = {"a": {"amount": "400.00"}, "b": ["first", "second"]}
    baseline = command_digest("BillingWorkflow.pay", "invoice", 1, body_a)

    assert baseline == command_digest("BillingWorkflow.pay", "invoice", 1, body_b)
    assert baseline != command_digest("ClinicalWorkflow.pay", "invoice", 1, body_a)
    assert baseline != command_digest("BillingWorkflow.pay", "other-invoice", 1, body_a)
    assert baseline != command_digest("BillingWorkflow.pay", "invoice", 2, body_a)
    changed_amount = {"a": {"amount": "400.01"}, "b": ["first", "second"]}
    assert baseline != command_digest("BillingWorkflow.pay", "invoice", 1, changed_amount)
