"""Video Dubber application package."""

from app.config import AppConfig, load_config
from app.errors import (
    ApplicationError,
    AudioExtractionError,
    AuthenticationError,
    ConfigurationError,
    ConnectionError,
    DurationExceededError,
    FFmpegError,
    FFmpegNotFoundError,
    GeminiError,
    InputMediaError,
    InternalError,
    InvalidAudioError,
    InvalidModelError,
    MuxError,
    OutputError,
    ProbeError,
    QuotaExceededError,
    RateLimitError,
    SessionError,
)
from app.models import JobResult, MediaInfo, PipelineStage, StreamStats, TranslationStats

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
