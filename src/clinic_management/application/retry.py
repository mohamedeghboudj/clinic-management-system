"""Bound safe transport retries and resolve ambiguous commands before replay."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from random import SystemRandom
from time import monotonic
from uuid import UUID

from clinic_management.domain.shared.errors import DependencyUnavailableError

JITTER = SystemRandom().random


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    """Apply one timeout budget across reads, status lookups, waits and writes."""

    max_attempts: int = 3
    base_delay_seconds: float = 0.1
    max_delay_seconds: float = 1.0

    def __post_init__(self) -> None:
        """Reject invalid or unbounded configurations."""
        if (
            not 1 <= self.max_attempts <= 16
            or not math.isfinite(self.max_delay_seconds)
            or not 0 < self.base_delay_seconds <= self.max_delay_seconds
        ):
            raise ValueError("Invalid retry limits")

    def delay_for(self, attempt: int, jitter_sample: float) -> float:
        """Compute capped exponential backoff using an injected full-jitter sample."""
        if not 1 <= attempt <= self.max_attempts or not 0 <= jitter_sample <= 1:
            raise ValueError("Invalid attempt or jitter")
        return (
            min(self.max_delay_seconds, self.base_delay_seconds * (1 << (attempt - 1)))
            * jitter_sample
        )

    @staticmethod
    def allows_retry(operation: str, has_idempotency_key: bool) -> bool:
        """Allow a supported read or a mutation carrying its original command key."""
        return (operation == "GET" and not has_idempotency_key) or (
            operation in {"POST", "PATCH"} and has_idempotency_key
        )

    async def run[T](
        self,
        call: Callable[[UUID | None], Awaitable[T]],
        *,
        deadline: float,
        key: UUID | None = None,
        status: Callable[[UUID], Awaitable[T | None]] | None = None,
        jitter: Callable[[], float] = JITTER,
    ) -> T:
        """Run a safe read or the same keyed command, with caller cancellation propagated.

        Args:
            call: Safe read when keyless, otherwise the original immutable command.
            deadline: Absolute monotonic deadline shared by every attempt.
            key: Stable client key for a mutation.
            status: Authorized receipt lookup required before replaying any mutation.
            jitter: Sample in the inclusive unit interval.

        Returns:
            The original response or the previously committed receipt.
        """
        if key is not None and status is None:
            raise ValueError("Command retries require a receipt lookup")
        for attempt in range(1, self.max_attempts + 1):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    if attempt > 1 and key is not None and status is not None:
                        existing = await status(key)
                        if existing is not None:
                            return existing
                    return await call(key)
            except DependencyUnavailableError, TimeoutError, ConnectionError:
                if attempt < self.max_attempts:
                    await asyncio.sleep(
                        min(max(0, deadline - monotonic()), self.delay_for(attempt, jitter()))
                    )
        raise DependencyUnavailableError(
            code="RETRY_EXHAUSTED", message_key="transport.retry.exhausted"
        )
