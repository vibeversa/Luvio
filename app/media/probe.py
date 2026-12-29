"""FFprobe wrapper (PLAN Stage 1). Uses subprocess; no SDK calls."""

from __future__ import annotations

import json
from pathlib import Path

from app.errors import FFmpegNotFoundError, InputMediaError, ProbeError
from app.models import MediaInfo
from app.util.paths import find_bundled_binary


def find_ffprobe() -> Path:
    result = find_bundled_binary("ffprobe")
    if result is None:
        raise FFmpegNotFoundError("FFprobe not found in bundled application resources or PATH")
    return result


def probe_media(path: Path) -> MediaInfo:
    if not path.exists():
        raise InputMediaError(f"Input file does not exist: {path}")
    cmd = [
        str(find_ffprobe()),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    from app.util.process_manager import SubprocessManager

    result = SubprocessManager.run_tracked(cmd)
    if result.returncode != 0:
        raise ProbeError(f"FFprobe failed: {result.stderr}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise ProbeError(f"Failed to parse FFprobe output: {e}") from e

    duration = 0.0
    if "format" in data and "duration" in data["format"]:
        try:
            duration = float(data["format"]["duration"])
        except (ValueError, TypeError):
            pass

    has_video = has_audio = False
    video_codec = audio_codec = None
    sample_rate = channels = None
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            has_video = True
            video_codec = stream.get("codec_name")
        elif stream.get("codec_type") == "audio":
            has_audio = True
            audio_codec = stream.get("codec_name")
            try:
                sample_rate = int(stream["sample_rate"])
            except (KeyError, ValueError, TypeError):
                pass
            try:
                channels = int(stream["channels"])
            except (KeyError, ValueError, TypeError):
                pass
    return MediaInfo(
        duration_seconds=duration,
        has_video=has_video,
        has_audio=has_audio,
        video_codec=video_codec,
        audio_codec=audio_codec,
        audio_sample_rate=sample_rate,
        audio_channels=channels,
    )


def validate_source(path: Path, *, max_duration_s: float = 1800.0) -> MediaInfo:
    info = probe_media(path)
    if not info.has_audio:
        raise InputMediaError("Input media has no audio stream")
    if info.duration_seconds <= 0:
        raise ProbeError("Could not determine media duration")
    if info.duration_seconds > max_duration_s:
        from app.errors import DurationExceededError

        raise DurationExceededError(f"Duration {info.duration_seconds:.1f}s exceeds limit {max_duration_s:.1f}s")
    return info


def duration_ms(path: Path) -> int:
    return int(probe_media(path).duration_seconds * 1000)
