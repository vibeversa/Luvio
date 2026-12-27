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


def _extend_end_to_silence_ms(
    frames: bytes,
    width: int,
    channels: int,
    rate: int,
    end_ms: int,
    limit_ms: int,
    *,
    max_extend_ms: int = 400,
    silence_rms_db: float = -45.0,
    quiet_run_ms: int = 30,
    pad_ms: int = 60,
) -> int:
    """Extend a segment's end timestamp forward until speech decays to silence.

    Forced-alignment word timestamps are often quantized to 100ms boundaries,
    which can slice off the final 100-200ms of a spoken syllable/decay tail.
    Only extends when audio near ``end_ms`` is still active, stops once a
    ``quiet_run_ms`` run of near-silence is found (plus ``pad_ms`` natural tail),
    and never crosses ``limit_ms`` or ``end_ms + max_extend_ms``.
    """
    import math

    if width != 2 or channels != 1 or rate <= 0 or limit_ms <= end_ms:
        return end_ms

    total_samples = len(frames) // 2
    max_end = min(limit_ms, end_ms + max_extend_ms)
    if max_end <= end_ms:
        return end_ms

    win_ms = 10
    win_samples = max(1, int(win_ms * rate / 1000))
    thresh_amp = 32768.0 * (10.0 ** (silence_rms_db / 20.0))

    def _window_rms(start_sample: int) -> float:
        s0 = max(0, min(total_samples, start_sample))
        s1 = max(s0, min(total_samples, start_sample + win_samples))
        if s1 <= s0:
            return 0.0
        vals = struct.unpack(f"<{s1 - s0}h", frames[s0 * 2 : s1 * 2])
        return math.sqrt(sum(v * v for v in vals) / len(vals))

    # If the trailing 20ms before end_ms is already silent, keep end_ms unchanged.
    end_sample = int(end_ms * rate / 1000)
    pre_rms = _window_rms(max(0, end_sample - win_samples))
    if pre_rms < thresh_amp:
        return end_ms

    quiet_needed = max(1, quiet_run_ms // win_ms)
    quiet_count = 0
    cursor_ms = end_ms
    while cursor_ms < max_end:
        rms = _window_rms(int(cursor_ms * rate / 1000))
        if rms < thresh_amp:
            quiet_count += 1
            if quiet_count >= quiet_needed:
                return min(max_end, cursor_ms + pad_ms)
        else:
            quiet_count = 0
        cursor_ms += win_ms
    return max_end


def split_wav(
    src: Path,
    cuts: list[tuple[str, int, int]],
    out_dir: Path,
    *,
    max_end_ms_by_id: dict[str, int] | None = None,
) -> dict[str, Path]:
    """Cut src-local (segment_id, start_ms, end_ms) windows to WAVs.

    Windows are clamped to the file; zero-length windows produce valid
    (empty) WAVs so downstream stages keep a 1:1 segment mapping.
    When ``max_end_ms_by_id`` is provided, active speech tails are allowed to
    decay naturally into available inter-segment silence before cutting.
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
    total_frames = len(frames) // (width * params.nchannels)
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
        if max_end_ms_by_id is not None and hi > lo:
            limit_ms = max(hi, min(duration_ms, max_end_ms_by_id.get(seg_id, hi)))
            hi = _extend_end_to_silence_ms(frames, width, params.nchannels, rate, hi, limit_ms)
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
        # Allow active phonetic tails to finish naturally into the gap before the
        # next segment without crossing into its onset.
        max_end_ms_by_id: dict[str, int] = {}
        for i, (sid, _lo, hi) in enumerate(cuts):
            if i + 1 < len(cuts):
                next_lo = cuts[i + 1][1]
                max_end_ms_by_id[sid] = max(hi, min(dur, next_lo - 50))
            else:
                max_end_ms_by_id[sid] = dur
        out.update(split_wav(chunk_path, cuts, out_dir, max_end_ms_by_id=max_end_ms_by_id))
        offset += dur
    return out
