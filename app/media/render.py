"""Final render: stream-copy video, mux final mixed audio (PLAN sections 30, 53).

Video is stream-copied whenever possible; only the audio is processed.
Output is validated (PLAN section 45 gates) and atomically replaced, so
a RENDERED manifest entry always points at a verified final.mp4.
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

from app.errors import InputMediaError, MuxError

DEFAULT_DURATION_TOLERANCE_S = 1.0

# BCP-47-ish input -> ISO 639-2 MP4 language tags.
LANGUAGE_TAGS = {
    "en": "eng",
    "en-us": "eng",
    "en-gb": "eng",
    "fa": "fas",
    "fa-ir": "fas",
    "es": "spa",
    "de": "deu",
    "fr": "fra",
    "ar": "ara",
    "it": "ita",
    "pt": "por",
    "ru": "rus",
    "tr": "tur",
    "hi": "hin",
    "ur": "urd",
}


def audio_language_tag(language: str | None) -> str | None:
    """Map a language code to an MP4 audio language tag, if known."""
    if not language:
        return None
    code = language.strip().lower()
    if len(code) == 3 and code.isalpha():
        return code  # already an ISO 639-2 tag
    return LANGUAGE_TAGS.get(code)


def metadata_args(*, title: str | None = None, audio_language: str | None = None) -> list[str]:
    """FFmpeg output options for final MP4 metadata (PLAN section 53)."""
    args: list[str] = []
    if title:
        args += ["-metadata", f"title={title}"]
    tag = audio_language_tag(audio_language)
    if tag:
        args += ["-metadata:s:a:0", f"language={tag}"]
    return args


def final_output_path(job_dir: Path) -> Path:
    """Canonical final artifact: <job>/output/final.mp4 (PLAN section 32)."""
    return Path(job_dir) / "output" / "final.mp4"


def wav_peak(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        width = w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        return 0
    count = len(frames) // 2
    if count == 0:
        return 0
    return max((abs(s) for s in struct.unpack(f"<{count}h", frames[: count * 2])), default=0)


def render_final(
    ffmpeg_path: Path,
    input_video: Path,
    mixed_audio: Path,
    output_path: Path,
    *,
    audio_bitrate: str = "128k",
    title: str | None = None,
    audio_language: str | None = None,
    duration_tolerance_s: float = DEFAULT_DURATION_TOLERANCE_S,
    validate: bool = True,
    allow_video_pad: bool = True,
) -> Path:
    """Mux stream-copied video + final mixed audio, then validate.

    Raises:
        MuxError: on mux failure or failed post-mux quality gates.
    """
    from app.ffmpeg import mux_video_and_audio, probe_media
    from app.quality.checks import check_final_audio, check_final_video

    if not mixed_audio.exists():
        raise InputMediaError(f"Dubbed audio file does not exist: {mixed_audio}")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    if validate:
        mixed_info = probe_media(mixed_audio)
        issues = check_final_audio(mixed_info, peak=wav_peak(mixed_audio))
        if issues:
            raise MuxError(f"mixed audio failed gates: {', '.join(issues)}")

    mux_video_and_audio(
        ffmpeg_path=ffmpeg_path,
        input_video_path=input_video,
        dubbed_audio_path=mixed_audio,
        output_path=output_path,
        audio_bitrate=audio_bitrate,
        extra_args=metadata_args(title=title, audio_language=audio_language),
        allow_video_pad=allow_video_pad,
    )

    if validate:
        source_info = probe_media(input_video)
        final_info = probe_media(output_path)
        issues = check_final_video(source_info, final_info, duration_tolerance_s=duration_tolerance_s)
        if issues:
            raise MuxError(f"final video failed gates: {', '.join(issues)}")
    return output_path
