"""Core data models for the video dubber application."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


@dataclass(frozen=True)
class MediaInfo:
    """Information about input media file."""

    duration_seconds: float
    has_video: bool
    has_audio: bool
    video_codec: str | None = None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None


class PipelineStage(str, Enum):
    """Pipeline processing stages."""

    INIT = "init"
    VALIDATING = "validating"
    PROBING = "probing"
    STREAMING = "streaming"
    TRANSLATING = "translating"
    FINALIZING_AUDIO = "finalizing_audio"
    MUXING = "muxing"
    # Segment/quality path (durable; see app/manifest.py).
    SEGMENTED = "segmented"
    TRANSCRIBED = "transcribed"
    TRANSLATED = "translated"
    TTS_READY = "tts_ready"
    TIMED = "timed"
    MIXED = "mixed"
    RENDERED = "rendered"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class StreamStats:
    """Statistics for audio streaming."""

    bytes_read: int = 0
    chunks_read: int = 0
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class TranslationStats:
    """Statistics for translation session."""

    chunks_sent: int = 0
    chunks_received: int = 0
    input_bytes: int = 0
    output_bytes: int = 0
    session_duration_seconds: float = 0.0


@dataclass(frozen=True)
class JobResult:
    """Result of a complete dubbing job."""

    success: bool
    input_path: str
    output_path: str
    stage_reached: PipelineStage
    error_message: str | None = None
    stream_stats: StreamStats | None = None
    translation_stats: TranslationStats | None = None
    total_duration_seconds: float = 0.0
