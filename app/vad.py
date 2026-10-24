"""Minimal energy-based voice activity detection.

Not a replacement for a real ASR/diarization stage: it finds
speech-like regions (RMS above threshold) so the dubbing pipeline has a
timestamped timeline without a network provider. Real transcription text
comes from a TranscriptionProvider.
"""

from __future__ import annotations

import struct
import wave
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class VadConfig:
    sample_rate: int = 16000
    frame_ms: int = 20
    threshold_rms: float = 300.0
    min_speech_ms: int = 200
    min_silence_ms: int = 300
    pad_ms: int = 100


def _rms(samples: tuple[int, ...]) -> float:
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


def segment_pcm(
    pcm: bytes,
    *,
    config: VadConfig = VadConfig(),
    sample_width: int = 2,
) -> list[tuple[float, float]]:
    """Split mono s16 PCM into [(start_s, end_s)] speech regions."""
    if sample_width != 2:
        raise ValueError("only 16-bit PCM is supported")
    if not pcm:
        return []
    frame_samples = config.sample_rate * config.frame_ms // 1000
    frame_bytes = frame_samples * sample_width
    total_frames = len(pcm) // frame_bytes

    speech_flags: list[bool] = []
    for i in range(total_frames):
        raw = pcm[i * frame_bytes : (i + 1) * frame_bytes]
        samples = struct.unpack(f"<{frame_samples}h", raw)
        speech_flags.append(_rms(samples) >= config.threshold_rms)

    min_speech_frames = max(1, config.min_speech_ms // config.frame_ms)
    min_silence_frames = max(1, config.min_silence_ms // config.frame_ms)
    pad_frames = config.pad_ms // config.frame_ms

    regions: list[tuple[int, int]] = []
    start: int | None = None
    silence_run = 0
    for i, is_speech in enumerate(speech_flags):
        if is_speech:
            if start is None:
                start = i
            silence_run = 0
        else:
            if start is not None:
                silence_run += 1
                if silence_run >= min_silence_frames:
                    end = i - silence_run + 1
                    if end - start >= min_speech_frames:
                        regions.append((start, end))
                    start = None
                    silence_run = 0
    if start is not None:
        end = len(speech_flags)
        if end - start >= min_speech_frames:
            regions.append((start, end))

    frame_s = config.frame_ms / 1000.0
    out: list[tuple[float, float]] = []
    total_s = len(pcm) / (config.sample_rate * sample_width)
    for s, e in regions:
        s_pad = max(0, s - pad_frames)
        e_pad = min(total_frames, e + pad_frames)
        out.append((round(s_pad * frame_s, 3), round(min(e_pad * frame_s, total_s), 3)))
    return out


def segment_wav_file(path: Path, *, config: VadConfig = VadConfig()) -> list[tuple[float, float]]:
    """VAD over a mono 16-bit WAV file (resampling left to FFmpeg)."""
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError("VAD needs mono 16-bit WAV; extract with app.audio first")
        if wav.getframerate() != config.sample_rate:
            raise ValueError(
                f"VAD sample rate {wav.getframerate()} != {config.sample_rate}; re-extract at 16 kHz mono first"
            )
        pcm = wav.readframes(wav.getnframes())
    return segment_pcm(pcm, config=config)
