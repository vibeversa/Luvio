"""Per-segment timing planner.

Replaces the legacy single global ``atempo`` with local decisions:

- each segment keeps its source start timestamp;
- TTS output is fit into the source window with a small tempo correction;
- leftover time becomes leading/trailing silence (never time-compressed
  more than the safe ratio);
- impossible segments are flagged for regeneration instead of being
  force-stretched into chipmunk audio.
"""

from __future__ import annotations

from dataclasses import dataclass


MIN_SAFE_RATIO = 0.5
MAX_SAFE_RATIO = 2.0
# Beyond this we still allow FFmpeg's chained atempo (up to 4x) but mark
# the segment as degraded so QA can catch it.
MAX_DEGRADED_RATIO = 4.0


@dataclass(frozen=True)
class TimingPlan:
    segment_id: str
    source_start: float
    source_end: float
    target_duration: float
    audio_duration: float
    placed_start: float
    stretch_ratio: float
    leading_silence: float
    needs_regeneration: bool
    warning: str | None = None


def plan_segment(
    segment_id: str,
    source_start: float,
    source_end: float,
    audio_duration: float,
    *,
    max_safe_ratio: float = MAX_SAFE_RATIO,
) -> TimingPlan:
    target = max(0.0, source_end - source_start)
    if target <= 0:
        raise ValueError(f"segment {segment_id}: empty source window")
    if audio_duration <= 0:
        return TimingPlan(
            segment_id=segment_id,
            source_start=source_start,
            source_end=source_end,
            target_duration=target,
            audio_duration=audio_duration,
            placed_start=source_start,
            stretch_ratio=1.0,
            leading_silence=target,
            needs_regeneration=True,
            warning="missing TTS audio",
        )
    # tempo > 1 speeds up: source_len / tempo == target  -> tempo = audio/target
    ratio = audio_duration / target
    if MIN_SAFE_RATIO <= ratio <= max_safe_ratio:
        return TimingPlan(
            segment_id=segment_id,
            source_start=source_start,
            source_end=source_end,
            target_duration=target,
            audio_duration=audio_duration,
            placed_start=source_start,
            stretch_ratio=ratio,
            leading_silence=0.0,
            needs_regeneration=False,
        )
    if ratio < MIN_SAFE_RATIO:
        # TTS shorter than window: play at natural rate, pad with silence.
        return TimingPlan(
            segment_id=segment_id,
            source_start=source_start,
            source_end=source_end,
            target_duration=target,
            audio_duration=audio_duration,
            placed_start=source_start,
            stretch_ratio=1.0,
            leading_silence=0.0,
            needs_regeneration=False,
            warning=f"short TTS ({audio_duration:.2f}s < {target:.2f}s); padded",
        )
    if ratio <= MAX_DEGRADED_RATIO:
        return TimingPlan(
            segment_id=segment_id,
            source_start=source_start,
            source_end=source_end,
            target_duration=target,
            audio_duration=audio_duration,
            placed_start=source_start,
            stretch_ratio=max_safe_ratio,
            leading_silence=0.0,
            needs_regeneration=True,
            warning=f"long TTS squeezed {ratio:.2f}x (degraded)",
        )
    return TimingPlan(
        segment_id=segment_id,
        source_start=source_start,
        source_end=source_end,
        target_duration=target,
        audio_duration=audio_duration,
        placed_start=source_start,
        stretch_ratio=1.0,
        leading_silence=0.0,
        needs_regeneration=True,
        warning=f"impossible fit {ratio:.2f}x; needs regeneration",
    )


def plan_all(segments: list[tuple[str, float, float, float]]) -> list[TimingPlan]:
    """Plan ``[(segment_id, source_start, source_end, audio_duration)]``."""
    return [plan_segment(sid, s, e, d) for sid, s, e, d in segments]
