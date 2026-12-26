"""Deterministic quality gates per stage (PLAN section 45)."""

from __future__ import annotations

from app.models import MediaInfo

# Peak below this counts as effectively silent final audio.
SILENCE_PEAK = 100


def check_transcript(words: list) -> list[str]:
    issues = []
    if not words:
        issues.append("empty transcript")
    if any(w.start_ms is None or w.end_ms is None for w in words):
        issues.append("missing timestamps")
    by_speaker: dict[str, list] = {}
    for w in words:
        if w.start_ms is None or w.end_ms is None:
            continue
        by_speaker.setdefault(getattr(w, "speaker", None) or "default", []).append(w)
    has_overlap = False
    for spk_words in by_speaker.values():
        ordered_spk = sorted(spk_words, key=lambda w: w.start_ms)
        for a, b in zip(ordered_spk, ordered_spk[1:]):
            if b.start_ms < a.end_ms:
                has_overlap = True
                break
        if has_overlap:
            break
    if has_overlap:
        issues.append("overlapping timestamps")
    return issues


def check_translation(source_n: int, output: dict) -> list[str]:
    issues = []
    items = output.get("segments", [])
    if len(items) != source_n:
        issues.append("segment count mismatch")
    for it in items:
        if not it.get("id"):
            issues.append("ID missing")
        if not str(it.get("target", "")).strip():
            issues.append("empty target")
    return issues


def check_final_audio(info: MediaInfo, *, peak: int | None = None) -> list[str]:
    """Final-audio gates: exists, valid rate, not silent, not clipping."""
    issues = []
    if not info.has_audio:
        issues.append("missing audio stream")
    if info.audio_sample_rate is not None and info.audio_sample_rate <= 0:
        issues.append("invalid sample rate")
    if peak is not None:
        if peak < SILENCE_PEAK:
            issues.append("silent audio")
        if peak >= 32767:
            issues.append("clipping")
    return issues


def check_final_video(
    source: MediaInfo,
    final: MediaInfo,
    *,
    duration_tolerance_s: float = 1.0,
) -> list[str]:
    """Final-video gates: streams exist, duration matches source."""
    issues = []
    if not final.has_video:
        issues.append("missing video stream")
    if not final.has_audio:
        issues.append("missing audio stream")
    drift = abs(final.duration_seconds - source.duration_seconds)
    if drift > duration_tolerance_s:
        issues.append(f"duration mismatch: final={final.duration_seconds:.2f}s source={source.duration_seconds:.2f}s")
    return issues
