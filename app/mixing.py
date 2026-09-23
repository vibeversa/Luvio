"""Audio mixing: dialogue assembly + background bed + quality gates.

Honest limitation: without a source-separation model the "background" bed
is the attenuated original mix (speech still faintly present underneath).
True dialogue/background stem separation is future work; this module keeps
that seam explicit so a separator can slot in later without changing the
timing IR.
"""

from __future__ import annotations

import struct
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

from app.errors import FFmpegError, InputMediaError, MuxError
from app.timing import TimingPlan


@dataclass(frozen=True)
class MixWarning:
    code: str
    message: str


def read_mono_s16_wav(path: Path) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError(f"{path}: need mono 16-bit WAV for mixing")
        return wav.readframes(wav.getnframes()), wav.getframerate()


def write_mono_s16_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    from app.wav import WavWriter

    writer = WavWriter(path, sample_rate=sample_rate, channels=1, sample_width=2)
    try:
        if pcm:
            writer.write(pcm)
    finally:
        writer.close()


def _mix_samples(a: int, b: int) -> int:
    return max(-32768, min(32767, a + b))


def assemble_dialogue_track(
    total_duration_s: float,
    segments: list[tuple[float, bytes]],
    *,
    sample_rate: int,
) -> bytes:
    """Place per-segment PCM chunks at absolute start times.

    ``segments``: ``[(start_seconds, pcm_s16_mono)]``. Later segments win on
    overlap; gaps stay silent. All chunks must share ``sample_rate``.
    Uses bytearray slice assignment for O(1) sample memory overhead and C-level speed.
    """
    total_samples = int(total_duration_s * sample_rate)
    if total_samples <= 0:
        return b""
    track = bytearray(total_samples * 2)
    for start_s, pcm in segments:
        if not pcm:
            continue
        offset_samples = int(start_s * sample_rate)
        if offset_samples >= total_samples:
            continue
        sample_bytes = len(pcm) - (len(pcm) % 2)
        pcm_valid = pcm[:sample_bytes]
        start_byte = max(0, offset_samples * 2)
        end_byte = min(total_samples * 2, start_byte + len(pcm_valid))
        slice_len = end_byte - start_byte
        if slice_len > 0:
            track[start_byte:end_byte] = pcm_valid[:slice_len]
    return bytes(track)


def attenuate_pcm(pcm: bytes, db: float) -> bytes:
    import math

    gain = 10.0 ** (db / 20.0)
    count = len(pcm) // 2
    samples = struct.unpack(f"<{count}h", pcm[: count * 2])
    out = [max(-32768, min(32767, int(s * gain))) for s in samples]
    return struct.pack(f"<{count}h", *out) if out else b""


def mix_dialogue_with_bed(dialogue_pcm: bytes, bed_pcm: bytes) -> bytes:
    n = max(len(dialogue_pcm), len(bed_pcm)) // 2
    d = struct.unpack(f"<{n}h", dialogue_pcm[: n * 2].ljust(n * 2, b"\x00"))
    b = struct.unpack(f"<{n}h", bed_pcm[: n * 2].ljust(n * 2, b"\x00"))
    return struct.pack(f"<{n}h", *(_mix_samples(x, y) for x, y in zip(d, b)))


def quality_gates(
    plans: list[TimingPlan],
    *,
    peak_amplitude: int | None = None,
) -> list[MixWarning]:
    warnings: list[MixWarning] = []
    for p in plans:
        if p.needs_regeneration:
            warnings.append(MixWarning("timing", f"{p.segment_id}: {p.warning}"))
        if p.stretch_ratio > 2.0 or p.stretch_ratio < 0.5:
            warnings.append(
                MixWarning("stretch", f"{p.segment_id}: ratio {p.stretch_ratio:.2f}x outside [0.5, 2.0]")
            )
    if peak_amplitude is not None and peak_amplitude >= 32767:
        warnings.append(MixWarning("clipping", "mixed track hits full scale; reduce dialogue gain"))
    return warnings


def ffmpeg_mix(
    ffmpeg_path: Path,
    dialogue_wav: Path,
    background_wav: Path,
    output_wav: Path,
    *,
    bed_db: float = -20.0,
) -> None:
    """FFmpeg-level mix: attenuated bed + dialogue at unity (documented)."""
    for p in (dialogue_wav, background_wav):
        if not p.exists():
            raise InputMediaError(f"mix input missing: {p}")
    tmp = output_wav.with_suffix(output_wav.suffix + ".tmp")
    cmd = [
        str(ffmpeg_path),
        "-nostdin", "-loglevel", "error",
        "-i", str(dialogue_wav),
        "-i", str(background_wav),
        "-filter_complex",
        f"[1:a]volume={bed_db}dB[bed];[0:a][bed]amix=inputs=2:duration=longest:dropout_transition=0",
        "-y", "-f", "wav", str(tmp),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise MuxError(f"FFmpeg mix failed: {result.stderr}")
    try:
        from app.ffmpeg import atomic_replace

        atomic_replace(tmp, output_wav)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
