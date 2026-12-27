"""Measure repeatable doctor/day schedule read latencies using a monotonic timer."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date
from time import perf_counter
from uuid import UUID

from clinic_management.application.contracts.paging import PageRequest
from clinic_management.desktop.clients.scheduling import SchedulingClient
from clinic_management.domain.shared.errors import ClinicError


def percentile_ms(samples: Sequence[float], p: float) -> float:
    """Compute the nearest-rank percentile ``ceil(p * n)`` in milliseconds.

    Args:
        samples: Non-empty sequence of positive millisecond durations.
        p: Target quantile in ``(0.0, 1.0]`` (e.g. ``0.50`` or ``0.95``).

    Returns:
        The nearest-rank percentile duration in milliseconds.

    Raises:
        ValueError: If ``samples`` is empty or ``p`` is outside ``(0.0, 1.0]``.
    """
    if not samples:
        raise ValueError("samples must not be empty")
    if not 0.0 < p <= 1.0:
        raise ValueError("percentile p must be in (0.0, 1.0]")
    ordered = sorted(samples)
    rank = max(1, math.ceil(p * len(ordered)))
    return float(ordered[rank - 1])


async def measure_day(
    client: SchedulingClient,
    doctor_id: UUID,
    day: date,
    *,
    samples: int = 30,
) -> tuple[float, ...]:
    """Measure one cold read followed by ``samples`` warm doctor/day schedule reads.

    Successful warm durations are returned in milliseconds; failed reads are
    recorded without distorting warm latency percentiles.

    Args:
        client: Authenticated ``SchedulingClient`` instance.
        doctor_id: Target clinic doctor identifier.
        day: Clinic-local calendar date.
        samples: Number of warm samples to collect (default 30).

    Returns:
        Tuple of successful warm sample durations in milliseconds.

    Raises:
        ValueError: If ``samples`` is not positive.
    """
    _, durations, _ = await measure_day_summary(client, doctor_id, day, samples=samples)
    return durations


async def measure_day_summary(
    client: SchedulingClient,
    doctor_id: UUID,
    day: date,
    *,
    samples: int = 30,
) -> tuple[float | None, tuple[float, ...], int]:
    """Collect cold start, warm durations and failure count for a doctor/day read.

    Args:
        client: Authenticated ``SchedulingClient`` instance.
        doctor_id: Target clinic doctor identifier.
        day: Clinic-local calendar date.
        samples: Number of warm samples to collect.

    Returns:
        Tuple of ``(cold_ms, warm_durations_ms, failures)``.

    Raises:
        ValueError: If ``samples`` is not positive.
    """
    if samples < 1:
        raise ValueError("samples must be >= 1")
    page = PageRequest(limit=25)
    cold_ms: float | None = None
    failures = 0

    t0 = perf_counter()
    try:
        await client.schedule(doctor_id=doctor_id, day=day, page=page)
        cold_ms = (perf_counter() - t0) * 1000.0
    except (ClinicError, OSError, TimeoutError):
        failures += 1

    warm: list[float] = []
    for _ in range(samples):
        t_start = perf_counter()
        try:
            await client.schedule(doctor_id=doctor_id, day=day, page=page)
            warm.append((perf_counter() - t_start) * 1000.0)
        except (ClinicError, OSError, TimeoutError):
            failures += 1
    return cold_ms, tuple(warm), failures
