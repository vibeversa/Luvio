"""Quality metrics (Phase 5-6)."""

from __future__ import annotations


def duration_error_ms(source_ms: int, target_ms: int) -> int:
    return target_ms - source_ms


def duration_deviation(source_ms: int, target_ms: int) -> float:
    if source_ms <= 0:
        raise ValueError("source_ms must be positive")
    return abs(target_ms - source_ms) / source_ms
