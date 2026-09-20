"""Split TTS chunks into per-segment WAVs (PLAN section 21).

Split points come from alignment/matcher.py timings on the concatenated
artifact — never from blind slicing. Pure-Python WAV slicing (no FFmpeg)
keeps the cut deterministic and sample-exact.
"""

from __future__ import annotations

import wave
from pathlib import Path

from app.alignment.matcher import SegmentAudioTiming
from app.errors import InputMediaError, OutputError


def _params(path: Path) -> tuple:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getparams()
    except wave.Error as e:
        raise InputMediaError(f"not a readable WAV: {path} ({e})") from e


def wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        if rate <= 0:
            raise InputMediaError(f"invalid sample rate in {path}")
        return int(w.getnframes() * 1000 / rate)


def concat_wavs(paths: list[Path], out_path: Path) -> Path:
    """Concatenate chunk WAVs into one artifact for the second STT pass."""
    if not paths:
        raise ValueError("concat_wavs: no input paths")
    for p in paths:
        if not p.exists():
            raise InputMediaError(f"chunk missing: {p}")
    first = _params(paths[0])
    for p in paths[1:]:
        if _params(p)[:3] != first[:3]:
            raise OutputError(f"chunk params mismatch: {p} vs {paths[0]}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as out:
        out.setparams(first)
        for p in paths:
            with wave.open(str(p), "rb") as w:
                out.writeframes(w.readframes(w.getnframes()))
    return out_path


def split_wav(
    src: Path, cuts: list[tuple[str, int, int]], out_dir: Path
) -> dict[str, Path]:
    """Cut src-local (segment_id, start_ms, end_ms) windows to WAVs.

    Windows are clamped to the file; zero-length windows produce valid
    (empty) WAVs so downstream stages keep a 1:1 segment mapping.
    """
    if not src.exists():
        raise InputMediaError(f"chunk missing: {src}")
    out_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(src), "rb") as w:
        params = w.getparams()
        rate = w.getframerate()
        frames = w.readframes(w.getnframes())
    width = params.sampwidth
    total_frames = len(frames) // width
    duration_ms = int(total_frames * 1000 / rate) if rate else 0
    out: dict[str, Path] = {}
    for seg_id, start_ms, end_ms in cuts:
        lo = max(0, min(duration_ms, start_ms))
        hi = max(0, min(duration_ms, end_ms))
        if hi < lo:
            hi = lo
        fs = int(lo * rate / 1000)
        fe = int(hi * rate / 1000)
        chunk = frames[fs * width : fe * width]
        dst = out_dir / f"{seg_id}.wav"
        with wave.open(str(dst), "wb") as w:
            w.setparams(params)
            w.writeframes(chunk)
        out[seg_id] = dst
    return out


def split_all_chunks(
    chunk_segments: list[tuple[Path, list[str]]],
    timings_by_id: dict[str, SegmentAudioTiming],
    out_dir: Path,
) -> dict[str, Path]:
    """Split every chunk using global (concatenated-timeline) timings.

    Args:
        chunk_segments: (chunk WAV, segment IDs it contains) in the same
            order used to concatenate for the alignment STT pass.
        timings_by_id: matcher output keyed by segment ID (global ms).
    """
    missing = [
        sid
        for _, ids in chunk_segments
        for sid in ids
        if sid not in timings_by_id
    ]
    if missing:
        raise ValueError(f"split_all_chunks: missing timings for {missing}")
    out: dict[str, Path] = {}
    offset = 0
    for chunk_path, seg_ids in chunk_segments:
        dur = wav_duration_ms(chunk_path)
        cuts = [
            (
                sid,
                timings_by_id[sid].start_ms - offset,
                timings_by_id[sid].end_ms - offset,
            )
            for sid in seg_ids
        ]
        out.update(split_wav(chunk_path, cuts, out_dir))
        offset += dur
    return out
