"""Application error hierarchy with stable error codes."""

from __future__ import annotations


class ApplicationError(Exception):
    """Base class for all application errors."""

    def __init__(self, message: str, code: str = "APPLICATION_ERROR") -> None:
        self.code = code
        self.message = message
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


class ConfigurationError(ApplicationError):
    """Configuration or environment variable error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFIGURATION_ERROR")


class InputMediaError(ApplicationError):
    """Input media file not found or inaccessible."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INPUT_MEDIA_ERROR")


class DurationExceededError(ApplicationError):
    """Media duration exceeds configured maximum."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="DURATION_EXCEEDED_ERROR")


class FFmpegError(ApplicationError):
    """FFmpeg execution error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="FFMPEG_ERROR")


class FFmpegNotFoundError(FFmpegError):
    """FFmpeg executable not found in PATH."""

    def __init__(self, message: str = "FFmpeg not found") -> None:
        super().__init__(message)


class ProbeError(ApplicationError):
    """Media probing failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="PROBE_ERROR")


class AudioExtractionError(ApplicationError):
    """Audio extraction from media failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="AUDIO_EXTRACTION_ERROR")


class MuxError(ApplicationError):
    """Audio/video muxing failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="MUX_ERROR")


class GeminiError(ApplicationError):
    """Gemini API error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="GEMINI_ERROR")


class AuthenticationError(GeminiError):
    """Authentication with Gemini API failed."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class InvalidModelError(GeminiError):
    """Invalid model specified or model not available."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class RateLimitError(GeminiError):
    """Rate limit exceeded for Gemini API."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class QuotaExceededError(GeminiError):
    """Quota exceeded for Gemini API."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class SessionError(GeminiError):
    """Live session error."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ConnectionError(GeminiError):
    """Connection error to Gemini API."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class InvalidAudioError(ApplicationError):
    """Invalid audio format or content."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_AUDIO_ERROR")


class OutputError(ApplicationError):
    """Output file write error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="OUTPUT_ERROR")


class InternalError(ApplicationError):
    """Unexpected internal error."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INTERNAL_ERROR")


class TimingOverflowError(ApplicationError):
    """Segment timing exceeds safe limits even after repair/stretch."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TIMING_OVERFLOW_ERROR")


class AlignmentQualityError(ApplicationError):
    """Alignment quality or confidence below threshold."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="ALIGNMENT_QUALITY_ERROR")


class TranscriptionTimingError(ApplicationError):
    """Transcription missing required word timestamps."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TRANSCRIPTION_TIMING_ERROR")


def is_429_or_quota_error(exc: Exception) -> bool:
    """Return True if exception indicates a 429 status code, rate limit, or quota exhaustion."""
    if isinstance(exc, (RateLimitError, QuotaExceededError)):
        return True
    code = (
        getattr(exc, "code", None)
        or getattr(exc, "status_code", None)
        or getattr(exc, "http_status", None)
    )
    if code in (429, "429"):
        return True
    msg = str(exc).lower()
    return any(
        s in msg
        for s in (
            "429",
            "resource_exhausted",
            "quota exceeded",
            "quotaexceeded",
            "rate limit",
            "ratelimit",
        )
    )

