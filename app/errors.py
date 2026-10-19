"""Application error hierarchy with stable error codes."""

from __future__ import annotations

import builtins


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


class YtDlpNotFoundError(InputMediaError):
    """yt-dlp executable not found in PATH."""

    def __init__(
        self,
        message: str = "yt-dlp not found on PATH. Please install yt-dlp and ensure it is in your system PATH.",
    ) -> None:
        super().__init__(message)
        self.code = "YTDLP_NOT_FOUND"


class UrlValidationError(InputMediaError):
    """Source URL failed validation."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "INVALID_URL"


class MediaDownloadError(ApplicationError):
    """Failed to download source media from URL."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="DOWNLOAD_ERROR")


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
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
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


def is_invalid_key_error(exc: Exception) -> bool:
    """Return True only if the exception indicates that an API key is rejected/revoked.

    Rules:
    - 429 / RESOURCE_EXHAUSTED never evicts.
    - 401 / UNAUTHENTICATED always evicts.
    - 400 / INVALID_ARGUMENT evicts only with structured API_KEY_INVALID reason or explicit key message.
    - 403 / PERMISSION_DENIED evicts only if the message explicitly says key is leaked, disabled, or revoked.
    - Never uses bare-number substring matching on error text.
    """
    if is_429_or_quota_error(exc):
        return False
    if isinstance(exc, AuthenticationError):
        return True

    code = getattr(exc, "code", None) or getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    try:
        code_int = int(code) if code is not None else None
    except (ValueError, TypeError):
        code_int = None

    status = getattr(exc, "status", None)
    status_upper = status.upper() if isinstance(status, str) else ""

    # 401 / UNAUTHENTICATED always evicts
    if code_int == 401 or status_upper == "UNAUTHENTICATED":
        return True

    # Check structured details for ErrorInfo reason (e.g. API_KEY_INVALID)
    details = getattr(exc, "details", None)
    reasons: list[str] = []
    if isinstance(details, dict):
        error_dict = details.get("error", {}) if isinstance(details.get("error"), dict) else details
        raw_details_list = error_dict.get("details", []) if isinstance(error_dict, dict) else []
        if isinstance(raw_details_list, list):
            for d in raw_details_list:
                if isinstance(d, dict) and "reason" in d:
                    reasons.append(str(d["reason"]).upper())
    elif isinstance(details, list):
        for d in details:
            if isinstance(d, dict) and "reason" in d:
                reasons.append(str(d["reason"]).upper())

    if any(r in ("API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_REVOKED", "API_KEY_DISABLED") for r in reasons):
        return True

    msg = ""
    if hasattr(exc, "message") and isinstance(exc.message, str):
        msg = exc.message.lower()
    else:
        msg = str(exc).lower()

    key_invalid_phrases = (
        "api key not valid",
        "api_key_invalid",
        "api key expired",
        "api key has been disabled",
        "api key was reported as leaked",
        "api key is invalid",
        "invalid api key",
        "api key not found",
    )

    # 400 with explicit key invalid phrase/reason evicts; plain 400 never evicts
    if code_int == 400 or status_upper == "INVALID_ARGUMENT":
        return any(phrase in msg for phrase in key_invalid_phrases)

    # 403 / PERMISSION_DENIED: does NOT evict by default (can be model tier/region).
    # Evicts only if message explicitly says the key is leaked, disabled, or revoked.
    if code_int == 403 or status_upper == "PERMISSION_DENIED":
        key_revocation_phrases = (
            "api key was reported as leaked",
            "api key has been disabled",
            "api key expired",
            "api key not valid",
            "api_key_invalid",
            "api key is revoked",
            "api key revoked",
        )
        return any(phrase in msg for phrase in key_revocation_phrases)

    return any(phrase in msg for phrase in key_invalid_phrases)


def is_transient_error(exc: Exception) -> bool:
    """Return True if the exception indicates a transient server/network failure suitable for backoff retry.

    Rules:
    - 429 is never classified as transient (handled exclusively by quota/key rotation).
    - Invalid key errors are never transient.
    - True for structured HTTP 500, 502, 503, 504 and status UNAVAILABLE, INTERNAL, DEADLINE_EXCEEDED.
    - True for transport connection drops and timeouts (httpx, socket, asyncio, SessionError).
    """
    if is_429_or_quota_error(exc):
        return False
    if is_invalid_key_error(exc):
        return False

    # Confirmed transport exceptions
    if isinstance(exc, (ConnectionError, SessionError, builtins.ConnectionError, builtins.TimeoutError)):
        return True

    try:
        import httpx

        if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
            return True
    except ImportError:
        pass

    try:
        from google.auth import exceptions as auth_exceptions

        if isinstance(exc, auth_exceptions.TransportError):
            return True
    except ImportError:
        pass

    code = getattr(exc, "code", None) or getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    try:
        code_int = int(code) if code is not None else None
    except (ValueError, TypeError):
        code_int = None

    if code_int in (500, 502, 503, 504):
        return True

    status = getattr(exc, "status", None)
    if isinstance(status, str):
        status_upper = status.upper()
        if status_upper in (
            "UNAVAILABLE",
            "INTERNAL",
            "DEADLINE_EXCEEDED",
            "SERVICE_UNAVAILABLE",
            "GATEWAY_TIMEOUT",
        ):
            return True

    return False
