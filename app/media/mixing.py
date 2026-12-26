"""Audio mixing: duck original + dubbed speech, normalize/limit.

V2 (PLAN section 29): speech timeline -> duck original mix ->
add dubbed speech. Real dialogue/background separation is V2.1, so the
"background" stays the original mix ducked under speech (documented).

Envelope ducking (not uniform attenuation): the bed stays at unity
outside speech windows and dips to ``bed_db`` under speech with linear
attack/release ramps. Output is peak-normalized with clipping protection.
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

from app.domain.models import DubbingProject
from app.errors import InputMediaError

DEFAULT_BED_DB = -28.0
DEFAULT_ATTACK_MS = 80.0
DEFAULT_RELEASE_MS = 250.0
DEFAULT_TARGET_PEAK = 30000
DEFAULT_DIALOGUE_DB = 4.0


def _unpack(pcm: bytes) -> list[int]:
    count = len(pcm) // 2
    return list(struct.unpack(f"<{count}h", pcm[: count * 2])) if count else []


def _pack(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples) if samples else b""


def read_wav(path: Path) -> tuple[bytes, int]:
    """Read mono 16-bit WAV -> (pcm, sample_rate)."""
    if not path.exists():
        raise InputMediaError(f"mix input missing: {path}")
    with wave.open(str(path), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise InputMediaError(f"{path}: need mono 16-bit WAV for mixing")
        return w.readframes(w.getnframes()), w.getframerate()


def write_wav(path: Path, pcm: bytes, sample_rate: int) -> Path:
    from app.wav import WavWriter

    path.parent.mkdir(parents=True, exist_ok=True)
    writer = WavWriter(path, sample_rate=sample_rate, channels=1, sample_width=2)
    try:
        if pcm:
            writer.write(pcm)
    finally:
        writer.close()
    return path


def resample_mono_s16(pcm: bytes, from_rate: int, to_rate: int) -> bytes:
    """Linear-interpolation resampler for mono s16 (bed -> dialogue rate)."""
    if from_rate <= 0 or to_rate <= 0:
        raise ValueError("sample rates must be positive")
    if from_rate == to_rate:
        return pcm
    src = _unpack(pcm)
    if not src:
        return b""
    n_out = max(1, int(round(len(src) * to_rate / from_rate)))
    out = []
    for i in range(n_out):
        pos = i * (len(src) - 1) / max(1, n_out - 1) if n_out > 1 else 0.0
        lo = int(pos)
        frac = pos - lo
        hi = min(lo + 1, len(src) - 1)
        out.append(int(round(src[lo] * (1 - frac) + src[hi] * frac)))
    return _pack(out)


def assemble_dialogue_track(
    total_duration_s: float,
    segments: list[tuple[float, bytes]],
    *,
    sample_rate: int,
) -> bytes:
    """Place per-segment PCM chunks at absolute start times.

    ``segments``: ``[(start_seconds, pcm_s16_mono)]``.
    When segments overlap in time (e.g. multi-speaker polyphonic dialogue),
    their audio samples are summed in unclipped integer space and clamped to int16.
    Non-overlapping segments use an O(1) byte-slice copy path. Gaps stay silent.
    All chunks must share ``sample_rate``.
    """
    total_samples = int(total_duration_s * sample_rate)
    if total_samples <= 0:
        return b""

    has_overlap = False
    prev_end_sample = 0
    valid_segments: list[tuple[int, bytes]] = []
    for start_s, pcm in sorted(segments, key=lambda x: x[0]):
        if not pcm:
            continue
        offset_samples = int(start_s * sample_rate)
        if offset_samples >= total_samples:
            continue
        sample_bytes = len(pcm) - (len(pcm) % 2)
        if sample_bytes <= 0:
            continue
        sample_count = sample_bytes // 2
        if offset_samples + sample_count <= 0:
            continue
        pcm_valid = pcm[:sample_bytes]
        valid_segments.append((offset_samples, pcm_valid))
        if offset_samples < prev_end_sample:
            has_overlap = True
        prev_end_sample = max(prev_end_sample, offset_samples + sample_count)

    # Fast path: strictly non-overlapping placement with O(1) bytearray slicing
    if not has_overlap:
        track = bytearray(total_samples * 2)
        for offset_samples, pcm_valid in valid_segments:
            if offset_samples < 0:
                pcm_valid = pcm_valid[(-offset_samples) * 2 :]
                offset_samples = 0
            start_byte = offset_samples * 2
            end_byte = min(total_samples * 2, start_byte + len(pcm_valid))
            slice_len = end_byte - start_byte
            if slice_len > 0:
                track[start_byte:end_byte] = pcm_valid[:slice_len]
        return bytes(track)

    # Polyphonic path: accumulate overlapping samples in 32-bit int space
    import array
    import sys

    track_samples = array.array("i", [0]) * total_samples
    for offset_samples, pcm_valid in valid_segments:
        sample_count = len(pcm_valid) // 2
        seg_samples = struct.unpack(f"<{sample_count}h", pcm_valid)
        if offset_samples < 0:
            src_start = -offset_samples
            dst_start = 0
            place_count = min(sample_count - src_start, total_samples)
        else:
            src_start = 0
            dst_start = offset_samples
            place_count = min(sample_count, total_samples - dst_start)
        for i in range(place_count):
            track_samples[dst_start + i] += seg_samples[src_start + i]

    clamped = array.array(
        "h",
        (-32768 if s < -32768 else (32767 if s > 32767 else s) for s in track_samples),
    )
    if sys.byteorder != "little":
        clamped.byteswap()
    return clamped.tobytes()


def render_dialogue_track(
    project: DubbingProject,
    fitted_by_id: dict[str, Path],
    out_path: Path,
    *,
    sample_rate: int | None = None,
    total_duration_ms: int | None = None,
    placements_ms: dict[str, int] | None = None,
) -> Path:
    """Place per-segment fitted WAVs at their planned starts over silence.

    Placement defaults to source start timestamps unless explicit
    voice onset placements are provided via placements_ms.
    """
    missing = [s.id for s in project.segments if s.id not in fitted_by_id]
    if missing:
        raise InputMediaError(f"dialogue render missing fitted audio for {missing}")
    rate = sample_rate
    placed: list[tuple[float, bytes]] = []
    for seg in project.segments:
        pcm, seg_rate = read_wav(fitted_by_id[seg.id])
        if rate is None:
            rate = seg_rate
        if seg_rate != rate:
            pcm = resample_mono_s16(pcm, seg_rate, rate)
        placed_ms = (placements_ms or {}).get(seg.id, seg.start_ms)
        placed.append((placed_ms / 1000.0, pcm))
    assert rate is not None
    total_s = (
        (total_duration_ms / 1000.0)
        if total_duration_ms is not None
        else max((s.end_ms for s in project.segments), default=0) / 1000.0
    )
    track = assemble_dialogue_track(total_s, placed, sample_rate=rate)
    return write_wav(out_path, track, rate)


def speech_windows_ms(
    project: DubbingProject,
    fitted_durations_ms: dict[str, int] | None = None,
    placements_ms: dict[str, int] | None = None,
    *,
    head_padding_ms: int = 0,
    tail_padding_ms: int = 150,
    merge_gap_ms: int = 350,
) -> list[tuple[int, int]]:
    """Speech windows driving the ducking envelope.

    To prevent the original speaker's voice from surging back to full
    volume when the dubbed audio finishes earlier than the original, each
    window spans from the minimum of the segment start and placed start (minus head_padding_ms)
    to the MAXIMUM of the original segment end and the placed dubbed audio end,
    plus tail_padding_ms.
    Adjacent windows separated by less than merge_gap_ms are merged to avoid
    rapid volume pumping during short pauses.
    """
    raw_windows: list[tuple[int, int]] = []
    for seg in project.segments:
        fitted_dur = (fitted_durations_ms or {}).get(seg.id, seg.source_duration_ms)
        placed_start = (placements_ms or {}).get(seg.id, seg.start_ms)
        win_start = max(0, min(seg.start_ms, placed_start) - head_padding_ms)
        # Ducking must cover the full original speech span AND dubbed speech span
        win_end = max(seg.end_ms, placed_start + max(0, fitted_dur)) + tail_padding_ms
        raw_windows.append((win_start, win_end))

    if not raw_windows:
        return []

    raw_windows.sort(key=lambda w: w[0])
    merged: list[tuple[int, int]] = [raw_windows[0]]
    for start, end in raw_windows[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + merge_gap_ms:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def ducking_envelope(
    total_samples: int,
    speech_windows_samples: list[tuple[int, int]],
    *,
    duck_gain: float,
    attack_samples: int,
    release_samples: int,
) -> list[float]:
    """Per-sample bed gain: 1.0 outside speech, duck_gain under it.

    Linear attack ramp into speech, linear release ramp out. Later
    windows win on overlap; output length == total_samples.
    Supports duck_gain == 0.0 for complete muting under speech.
    """
    if not 0.0 <= duck_gain <= 1.0:
        raise ValueError("duck_gain must be in [0, 1]")
    env = [1.0] * total_samples
    for start, end in speech_windows_samples:
        s = max(0, start)
        e = min(total_samples, max(s, end))
        a = max(0, min(attack_samples, e - s)) if s > 0 else 0
        r = max(0, min(release_samples, total_samples - e))
        for i in range(s, e):
            k = min(i - s, a)
            g = duck_gain + (1.0 - duck_gain) * (1 - k / a) if a else duck_gain
            env[i] = min(env[i], g)
        for i in range(e, min(total_samples, e + r)):
            k = e + r - i
            g = duck_gain + (1.0 - duck_gain) * (1 - k / r) if r else 1.0
            env[i] = min(env[i], g)
    return env


def apply_envelope(bed: list[int], envelope: list[float]) -> list[int]:
    n = min(len(bed), len(envelope))
    return [max(-32768, min(32767, int(round(s * envelope[i])))) for i, s in enumerate(bed[:n])]


def mix_pcm(dialogue: list[int], bed: list[int]) -> list[int]:
    """Sum dialogue and bed in unclipped space to preserve headroom for normalization."""
    n = max(len(dialogue), len(bed))
    out = []
    for i in range(n):
        d = dialogue[i] if i < len(dialogue) else 0
        b = bed[i] if i < len(bed) else 0
        out.append(d + b)
    return out


def peak(samples: list[int]) -> int:
    return max((abs(s) for s in samples), default=0)


def normalize_and_limit(samples: list[int], *, target_peak: int = DEFAULT_TARGET_PEAK) -> list[int]:
    """Peak-normalize toward target_peak; always clamp to int16."""
    if target_peak <= 0 or target_peak > 32767:
        raise ValueError("target_peak must be in (0, 32767]")
    p = peak(samples)
    if p == 0:
        return list(samples)
    gain = min(target_peak / p, 32767 / p)
    return [max(-32768, min(32767, int(round(s * gain)))) for s in samples]


def mix_final(
    dialogue_wav: Path,
    background_wav: Path,
    out_path: Path,
    speech_windows_ms_: list[tuple[int, int]],
    *,
    dialogue_db: float = 0.0,
    bed_db: float = DEFAULT_BED_DB,
    attack_ms: float = DEFAULT_ATTACK_MS,
    release_ms: float = DEFAULT_RELEASE_MS,
    target_peak: int = DEFAULT_TARGET_PEAK,
    mute_speech: bool = False,
) -> Path:
    """V2 mix: envelope-ducked original + dubbed speech, normalized/limited."""
    dialogue_pcm, rate = read_wav(dialogue_wav)
    bed_pcm, bed_rate = read_wav(background_wav)
    if bed_rate != rate:
        bed_pcm = resample_mono_s16(bed_pcm, bed_rate, rate)
    dialogue = _unpack(dialogue_pcm)
    bed = _unpack(bed_pcm)
    total = max(len(dialogue), len(bed))

    # Apply dialogue volume boost with soft limiting
    if dialogue_db != 0.0:
        gain = 10.0 ** (dialogue_db / 20.0)
        dialogue = [max(-32000, min(32000, int(round(s * gain)))) for s in dialogue]

    def to_samples(ms: float) -> int:
        return int(ms * rate / 1000)

    windows = [(to_samples(s), to_samples(e)) for s, e in speech_windows_ms_]
    duck_gain = 0.0 if mute_speech or bed_db <= -60.0 else 10.0 ** (bed_db / 20.0)
    env = ducking_envelope(
        total,
        windows,
        duck_gain=duck_gain,
        attack_samples=to_samples(attack_ms),
        release_samples=to_samples(release_ms),
    )
    bed_ducked = apply_envelope(bed + [0] * (total - len(bed)), env)
    mixed = mix_pcm(dialogue + [0] * (total - len(dialogue)), bed_ducked)
    return write_wav(out_path, _pack(normalize_and_limit(mixed, target_peak=target_peak)), rate)


def db_to_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


def wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        return int(w.getnframes() * 1000 / rate) if rate else 0


def _samples_at(pcm: bytes, rate: int, ms: int, n: int = 64) -> float:
    """Mean absolute amplitude of n samples at offset (test/diagnostic aid)."""
    s = _unpack(pcm)
    idx = int(ms * rate / 1000)
    window = s[idx : idx + n]
    return sum(abs(x) for x in window) / max(1, len(window))
