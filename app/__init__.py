"""Video Dubber application package."""

from app.errors import (
    ApplicationError,
    ConfigurationError,
    InputMediaError,
    DurationExceededError,
    FFmpegError,
    FFmpegNotFoundError,
    ProbeError,
    AudioExtractionError,
    MuxError,
    GeminiError,
    AuthenticationError,
    InvalidModelError,
    RateLimitError,
    QuotaExceededError,
    SessionError,
    ConnectionError,
    InvalidAudioError,
    OutputError,
    InternalError,
)
from app.models import MediaInfo, PipelineStage, StreamStats, TranslationStats, JobResult
from app.config import AppConfig, load_config

__all__ = [
    # Errors
    "ApplicationError",
    "ConfigurationError",
    "InputMediaError",
    "DurationExceededError",
    "FFmpegError",
    "FFmpegNotFoundError",
    "ProbeError",
    "AudioExtractionError",
    "MuxError",
    "GeminiError",
    "AuthenticationError",
    "InvalidModelError",
    "RateLimitError",
    "QuotaExceededError",
    "SessionError",
    "ConnectionError",
    "InvalidAudioError",
    "OutputError",
    "InternalError",
    # Models
    "MediaInfo",
    "PipelineStage",
    "StreamStats",
    "TranslationStats",
    "JobResult",
    # Config
    "AppConfig",
    "load_config",
]
