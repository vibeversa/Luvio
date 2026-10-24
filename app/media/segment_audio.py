"""Split TTS chunks into per-segment WAVs (PLAN section 21).

Split points come from alignment/matcher.py timings on the concatenated
artifact — never from blind slicing. Pure-Python WAV slicing (no FFmpeg)
keeps the cut deterministic and sample-exact.
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

from app.alignment.matcher import SegmentAudioTiming
from app.errors import InputMediaError, OutputError


def _nearest_zero_crossing(frames: bytes, width: int, idx_samples: int, search_samples: int) -> int:
    total_samples = len(frames) // width
    lo = max(0, idx_samples - search_samples)
    hi = min(total_samples, idx_samples + search_samples)
    if hi <= lo + 1:
        return idx_samples
    window = struct.unpack(f"<{hi - lo}h", frames[lo * width : hi * width])
    best, best_dist = idx_samples, search_samples + 1
    for i in range(1, len(window)):
        if (window[i - 1] < 0) != (window[i] < 0) or window[i] == 0:
            dist = abs((lo + i) - idx_samples)
            if dist < best_dist:
                best, best_dist = lo + i, dist
    return best


def _apply_fade(samples: list[int], fade_samples: int) -> list[int]:
    n = len(samples)
    f = min(fade_samples, n // 2)
    if f <= 0:
        return samples
    out = list(samples)
    for i in range(f):
        factor = i / f
        out[i] = int(out[i] * factor)
        out[n - 1 - i] = int(out[n - 1 - i] * factor)
    return out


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


def split_wav(src: Path, cuts: list[tuple[str, int, int]], out_dir: Path) -> dict[str, Path]:
    """Cut src-local (segment_id, start_ms, end_ms) windows to WAVs.

    Windows are clamped to the file; zero-length windows produce valid
    (empty) WAVs so downstream stages keep a 1:1 segment mapping.
    Applies zero-crossing alignment and smooth edge fades to prevent boundary clicks.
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
    ZC_SEARCH_MS = 10
    FADE_MS = 8
    search_samples = int(ZC_SEARCH_MS * rate / 1000) if rate else 0
    fade_samples = int(FADE_MS * rate / 1000) if rate else 0

    out: dict[str, Path] = {}
    for seg_id, start_ms, end_ms in cuts:
        lo = max(0, min(duration_ms, start_ms))
        hi = max(0, min(duration_ms, end_ms))
        if hi < lo:
            hi = lo
        fs = int(lo * rate / 1000)
        fe = int(hi * rate / 1000)
        if width == 2 and params.nchannels == 1 and fe > fs:
            fs = _nearest_zero_crossing(frames, width, fs, search_samples)
            fe = _nearest_zero_crossing(frames, width, fe, search_samples)
            if fe < fs:
                fe = fs
        chunk = frames[fs * width : fe * width]
        if width == 2 and params.nchannels == 1 and chunk:
            n_samples = len(chunk) // 2
            samples = list(struct.unpack(f"<{n_samples}h", chunk))
            chunk = struct.pack(f"<{n_samples}h", *_apply_fade(samples, fade_samples))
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
    missing = [sid for _, ids in chunk_segments for sid in ids if sid not in timings_by_id]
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
