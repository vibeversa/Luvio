"""Alignment confidence scoring (PLAN sections 20, 25)."""

from __future__ import annotations

# Below this, a segment counts as poorly aligned and its TTS chunk is a
# candidate for chunk-level regeneration (PLAN section 25).
LOW_CONFIDENCE_THRESHOLD = 0.60


def confidence(matched: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return max(0.0, min(1.0, matched / total))


def grade(value: float) -> str:
    """high >= 0.9, medium >= 0.6, else low."""
    if value >= 0.9:
        return "high"
    if value >= LOW_CONFIDENCE_THRESHOLD:
        return "medium"
    return "low"


def needs_regeneration(value: float) -> bool:
    return value < LOW_CONFIDENCE_THRESHOLD
