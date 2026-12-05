"""Bounded retry, cancellation and recovery acceptance checks."""

import asyncio
from time import monotonic
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from clinic_management.application.retry import RetryPolicy
from clinic_management.domain.shared.errors import DependencyUnavailableError


def test_retry_limits() -> None:
    """Reject invalid limits and invalid jitter samples."""
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    policy = RetryPolicy()
    for attempt, sample in [(0, 0), (1, -1)]:
        with pytest.raises(ValueError):
            policy.delay_for(attempt, sample)
    assert policy.delay_for(2, 0.5) == 0.1


def test_retry_outcomes() -> None:
    """Resolve unknown commits before any second write and propagate cancellation."""

    async def verify() -> None:
        """Exercise a missed receipt, a matching receipt and exhausted reads."""
        policy = RetryPolicy(base_delay_seconds=0.001)
        stop = monotonic() + 5
        key = uuid4()
        send = AsyncMock(side_effect=[TimeoutError(), 42])
        lookup = AsyncMock(return_value=None)
        assert await policy.run(send, deadline=stop, key=key, status=lookup) == 42
        assert send.await_count == 2
        lookup.assert_awaited_once_with(key)
        send = AsyncMock(side_effect=ConnectionError())
        lookup = AsyncMock(return_value=41)
        assert await policy.run(send, deadline=stop, key=key, status=lookup) == 41
        send.assert_awaited_once_with(key)
        with pytest.raises(ValueError):
            await policy.run(send, deadline=stop, key=key)
        with pytest.raises(DependencyUnavailableError):
            await policy.run(send, deadline=monotonic() - 1)
        with pytest.raises(DependencyUnavailableError):
            await policy.run(send, deadline=stop)
        with pytest.raises(asyncio.CancelledError):
            await policy.run(AsyncMock(side_effect=asyncio.CancelledError()), deadline=stop)

    asyncio.run(verify())
