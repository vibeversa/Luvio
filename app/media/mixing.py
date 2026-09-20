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

DEFAULT_BED_DB = -20.0
DEFAULT_ATTACK_MS = 150.0
DEFAULT_RELEASE_MS = 300.0
DEFAULT_TARGET_PEAK = 30000


def mix_ducked(
    dialogue_wav: Path, background_wav: Path, out_path: Path, *, bed_db: float = -20.0
) -> Path:
    """Legacy uniform-bed mix (kept for compatibility)."""
    from app.segment_pipeline import mix_with_background_bed

    return mix_with_background_bed(dialogue_wav, background_wav, out_path, bed_db=bed_db)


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
    from app.mixing import write_mono_s16_wav

    path.parent.mkdir(parents=True, exist_ok=True)
    write_mono_s16_wav(path, pcm, sample_rate)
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


def render_dialogue_track(
    project: DubbingProject,
    fitted_by_id: dict[str, Path],
    out_path: Path,
    *,
    sample_rate: int | None = None,
    total_duration_ms: int | None = None,
) -> Path:
    """Place per-segment fitted WAVs at their source starts over silence.

    Placement is the immutable source timeline (Case A: place + pad);
    fitted audio already carries any local atempo correction.
    """
    from app.mixing import assemble_dialogue_track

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
        placed.append((seg.start_ms / 1000.0, pcm))
    assert rate is not None
    total_s = (
        (total_duration_ms / 1000.0)
        if total_duration_ms is not None
        else max((s.end_ms for s in project.segments), default=0) / 1000.0
    )
    track = assemble_dialogue_track(total_s, placed, sample_rate=rate)
    return write_wav(out_path, track, rate)


def speech_windows_ms(
    project: DubbingProject, fitted_durations_ms: dict[str, int] | None = None
) -> list[tuple[int, int]]:
    """Dubbed-speech windows driving the ducking envelope.

    Each window starts at the source start; its length is the fitted
    audio duration when known, else the source window.
    """
    windows = []
    for seg in project.segments:
        dur = (fitted_durations_ms or {}).get(seg.id, seg.source_duration_ms)
        windows.append((seg.start_ms, seg.start_ms + max(0, dur)))
    return windows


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
    """
    if not 0.0 < duck_gain <= 1.0:
        raise ValueError("duck_gain must be in (0, 1]")
    env = [1.0] * total_samples
    for start, end in speech_windows_samples:
        s = max(0, start)
        e = min(total_samples, max(s, end))
        a = max(0, min(attack_samples, e - s))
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
    n = max(len(dialogue), len(bed))
    out = []
    for i in range(n):
        d = dialogue[i] if i < len(dialogue) else 0
        b = bed[i] if i < len(bed) else 0
        out.append(max(-32768, min(32767, d + b)))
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
    bed_db: float = DEFAULT_BED_DB,
    attack_ms: float = DEFAULT_ATTACK_MS,
    release_ms: float = DEFAULT_RELEASE_MS,
    target_peak: int = DEFAULT_TARGET_PEAK,
) -> Path:
    """V2 mix: envelope-ducked original + dubbed speech, normalized/limited."""
    dialogue_pcm, rate = read_wav(dialogue_wav)
    bed_pcm, bed_rate = read_wav(background_wav)
    if bed_rate != rate:
        bed_pcm = resample_mono_s16(bed_pcm, bed_rate, rate)
    dialogue = _unpack(dialogue_pcm)
    bed = _unpack(bed_pcm)
    total = max(len(dialogue), len(bed))

    def to_samples(ms: float) -> int:
        return int(ms * rate / 1000)

    windows = [
        (to_samples(s), to_samples(e)) for s, e in speech_windows_ms_
    ]
    duck_gain = 10.0 ** (bed_db / 20.0)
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
