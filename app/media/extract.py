"""Audio extraction to WAV (PLAN Stage 1). Uses subprocess FFmpeg."""

from __future__ import annotations

from pathlib import Path

from app.errors import AudioExtractionError, FFmpegNotFoundError, InputMediaError
from app.util.paths import find_bundled_binary


def find_ffmpeg() -> Path:
    result = find_bundled_binary("ffmpeg")
    if result is None:
        raise FFmpegNotFoundError("FFmpeg not found in bundled application resources or PATH")
    return result


def extract_source_audio(
    input_path: Path,
    out_path: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> Path:
    """Extract source audio to clean WAV suitable for transcription.

    Preferred artifact: source/audio.wav (PLAN section 4).
    """
    if not input_path.exists():
        raise InputMediaError(f"Input file does not exist: {input_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(find_ffmpeg()),
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-map",
        "0:a:0",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-f",
        "wav",
        "-y",
        str(out_path),
    ]
    from app.util.process_manager import SubprocessManager

    result = SubprocessManager.run_tracked(cmd)
    if result.returncode != 0:
        raise AudioExtractionError(f"Audio extraction failed: {result.stderr}")
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise AudioExtractionError(f"Extraction produced no output: {out_path}")
    return out_path
