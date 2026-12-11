"""Rolling, provider-attempt performance summaries for routing."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import median


@dataclass(frozen=True)
class PerformanceSample:
    model: str
    timestamp: float  # UTC epoch seconds, not a monotonic clock
    latency_ms: float  # completed provider attempt, excluding other attempts
    tokens_per_second: float | None = None  # None when unavailable


@dataclass(frozen=True)
class PerformanceSummary:
    median_tps: float | None
    p95_latency_ms: float | None
    throughput_count: int
    latency_count: int


def summarize_performance(
    samples: Iterable[PerformanceSample],
    *,
    now: float,
    window_seconds: float = 7 * 86400,
    min_throughput_samples: int = 10,
    min_latency_samples: int = 30,
    max_samples: int = 200,
) -> dict[str, PerformanceSummary]:
    """Summarize recent completed attempts independently by model.

    The caller must discard incomplete, failed, and canceled attempts. The
    most recent max_samples attempts per model are retained. Missing TPS does
    not discard valid latency. A metric with sparse evidence is unknown, not
    zero. p95 uses nearest rank rather than averaging (or interpolating) tails.
    Future timestamps and non-finite or non-positive metrics are ignored.
    """
    if (
        not math.isfinite(now)
        or not math.isfinite(window_seconds)
        or window_seconds <= 0
    ):
        raise ValueError(
            "now must be finite and window_seconds must be positive and finite"
        )
    if not 1 <= min_throughput_samples <= max_samples:
        raise ValueError("throughput minimum must be between 1 and max_samples")
    if not 1 <= min_latency_samples <= max_samples:
        raise ValueError("latency minimum must be between 1 and max_samples")

    grouped: dict[str, list[PerformanceSample]] = defaultdict(list)
    for sample in samples:
        if (
            sample.model
            and math.isfinite(sample.timestamp)
            and now - window_seconds <= sample.timestamp <= now
            and math.isfinite(sample.latency_ms)
            and sample.latency_ms > 0
        ):
            grouped[sample.model].append(sample)

    result = {}
    for model, rows in grouped.items():
        recent = sorted(rows, key=lambda row: row.timestamp, reverse=True)[:max_samples]
        latencies = sorted(row.latency_ms for row in recent)
        speeds = [
            row.tokens_per_second
            for row in recent
            if row.tokens_per_second is not None
            and math.isfinite(row.tokens_per_second)
            and row.tokens_per_second > 0
        ]
        result[model] = PerformanceSummary(
            median_tps=median(speeds)
            if len(speeds) >= min_throughput_samples
            else None,
            p95_latency_ms=(
                latencies[(95 * len(latencies) + 99) // 100 - 1]
                if len(latencies) >= min_latency_samples
                else None
            ),
            throughput_count=len(speeds),
            latency_count=len(latencies),
        )
    return result
