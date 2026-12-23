"""Canonical command identity used by every workflow and transport adapter."""

from __future__ import annotations

import json
from collections.abc import Mapping
from hashlib import sha256


def command_digest(
    operation: str,
    target: str,
    version: int | None,
    body: Mapping[str, object],
) -> bytes:
    """Hash normalized command components using the Sprint 2 wire contract.

    Args:
        operation: Qualified workflow operation name.
        target: Stable route/resource target; collection commands use their
            authorized business target.
        version: Expected aggregate version, or None for append-only commands.
        body: Validated normalized wire body, excluding target and version.

    Returns:
        A 32-byte SHA-256 digest suitable for command receipt persistence.
    """
    canonical = json.dumps(
        [operation, target, version, body],
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(canonical).digest()
