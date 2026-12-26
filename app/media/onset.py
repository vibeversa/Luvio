"""Acoustic voice onset detection and segment dialogue placement.

Detects when a speaker actually begins speaking within a segment window
so short dialogue utterances in longer segment windows are placed in sync
with the original speaker's onset rather than always anchoring at time 0.
"""

from __future__ import annotations

import json
import logging
import struct
import wave
from pathlib import Path

from app.domain.models import DubbingProject, WordTimestamp

logger = logging.getLogger("app.media.onset")


def detect_speech_onset_ms(
    audio_path: Path | None,
    start_ms: int,
    end_ms: int,
    *,
    frame_ms: int = 25,
    min_speech_frames: int = 2,
    silence_threshold_rms: float = 200.0,
    onset_grace_period_ms: int = 300,
) -> int:
    """Detect voice onset offset in milliseconds from start_ms within [start_ms, end_ms].

    Returns offset in milliseconds (relative to start_ms).
    If speech starts within onset_grace_period_ms, returns 0.
    If no speech detected or audio_path missing, returns 0.
    """
    if audio_path is None or not audio_path.exists():
        return 0
    if end_ms <= start_ms:
        return 0

    try:
        with wave.open(str(audio_path), "rb") as w:
            rate = w.getframerate()
            channels = w.getnchannels()
            width = w.getsampwidth()
            total_frames = w.getnframes()

            if width != 2 or rate <= 0:
                return 0

            start_frame = max(0, min(total_frames, int(start_ms * rate / 1000)))
            end_frame = max(start_frame, min(total_frames, int(end_ms * rate / 1000)))
            n_frames = end_frame - start_frame
            if n_frames <= 0:
                return 0

            w.setpos(start_frame)
            raw = w.readframes(n_frames)
    except Exception as exc:
        logger.warning("Failed to read audio for onset detection (%s): %s", audio_path, exc)
        return 0

    # Convert to mono samples
    sample_count = len(raw) // (2 * channels)
    if sample_count == 0:
        return 0

    if channels == 1:
        samples = list(struct.unpack(f"<{sample_count}h", raw[: sample_count * 2]))
    else:
        all_samples = struct.unpack(f"<{sample_count * channels}h", raw[: sample_count * channels * 2])
        # Average channels to mono
        samples = [sum(all_samples[i * channels : (i + 1) * channels]) // channels for i in range(sample_count)]

    frame_size = int(frame_ms * rate / 1000)
    if frame_size <= 0:
        return 0

    num_frames = len(samples) // frame_size
    if num_frames == 0:
        return 0

    energies: list[float] = []
    for i in range(num_frames):
        chunk = samples[i * frame_size : (i + 1) * frame_size]
        rms = (sum(s * s for s in chunk) / len(chunk)) ** 0.5
        energies.append(rms)

    # Estimate noise floor (15th percentile)
    sorted_energies = sorted(energies)
    floor_idx = max(0, int(len(sorted_energies) * 0.15))
    noise_floor = sorted_energies[floor_idx]
    threshold = max(silence_threshold_rms, noise_floor * 2.5)

    # Find first run of min_speech_frames above threshold
    consecutive = 0
    onset_frame = 0
    found = False
    for i, e in enumerate(energies):
        if e >= threshold:
            if consecutive == 0:
                onset_frame = i
            consecutive += 1
            if consecutive >= min_speech_frames:
                found = True
                break
        else:
            consecutive = 0

    if not found:
        return 0

    onset_ms = int(onset_frame * frame_ms)
    # If onset is within grace period, treat as starting at beginning
    if onset_ms <= onset_grace_period_ms:
        return 0

    total_window_ms = end_ms - start_ms
    return min(onset_ms, total_window_ms)


def load_word_timestamps(transcript_path: Path | None) -> list[WordTimestamp]:
    """Helper to load WordTimestamp list from transcript json if available."""
    if transcript_path is None or not transcript_path.exists():
        return []
    try:
        data = json.loads(transcript_path.read_text(encoding="utf-8"))
        items = data.get("words", []) if isinstance(data, dict) else data
        return [WordTimestamp.from_dict(w) for w in items if isinstance(w, dict)]
    except Exception:
        return []


def calculate_segment_placements(
    project: DubbingProject,
    fitted_durations_ms: dict[str, int],
    *,
    source_audio_path: Path | None = None,
    transcript_path: Path | None = None,
) -> dict[str, int]:
    """Calculate the placed start millisecond for each segment in the dialogue track.

    If a segment has short dialogue in a longer window and the speaker started
    speaking at middle or end, shifts the placement to synchronize with the voice onset.
    """
    words = load_word_timestamps(transcript_path)
    placements: dict[str, int] = {}

    for seg in project.segments:
        window_ms = seg.source_duration_ms
        fitted_ms = fitted_durations_ms.get(seg.id, window_ms)
        max_shift_ms = max(0, window_ms - fitted_ms)

        if max_shift_ms <= 150:
            # Utterance fills almost the entire window; place at start
            placements[seg.id] = seg.start_ms
            continue

        # 1. Acoustic voice onset detection
        acoustic_onset = detect_speech_onset_ms(source_audio_path, seg.start_ms, seg.end_ms)

        # 2. Check word timestamps from transcript if available
        word_onset = 0
        if words:
            seg_speaker = seg.speaker_id or "default"
            seg_words = [
                w
                for w in words
                if (w.speaker or "default") == seg_speaker and (seg.start_ms - 100) <= w.start_ms < seg.end_ms
            ]
            if seg_words:
                word_onset = max(0, seg_words[0].start_ms - seg.start_ms)

        # Prefer acoustic onset if detected; fall back to word onset
        chosen_onset = acoustic_onset if acoustic_onset > 0 else word_onset

        if chosen_onset > 0:
            # Constrain so audio never overflows segment window
            shift_ms = min(chosen_onset, max_shift_ms)
            placements[seg.id] = seg.start_ms + shift_ms
            logger.info(
                "Segment %s delayed onset sync: shift +%d ms (onset=%d ms, window=%d ms, tts=%d ms)",
                seg.id,
                shift_ms,
                chosen_onset,
                window_ms,
                fitted_ms,
            )
        else:
            placements[seg.id] = seg.start_ms

    return placements
