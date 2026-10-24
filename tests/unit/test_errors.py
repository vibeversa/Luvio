"""Unit tests for error hierarchy."""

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


class TestApplicationError:
    """Tests for base ApplicationError."""

    def test_application_error_has_code_and_message(self) -> None:
        """ApplicationError has stable code and message."""
        error = ApplicationError("Test message", "TEST_CODE")
        assert error.code == "TEST_CODE"
        assert error.message == "Test message"
        assert "[TEST_CODE] Test message" in str(error)

    def test_application_error_default_code(self) -> None:
        """ApplicationError defaults to APPLICATION_ERROR code."""
        error = ApplicationError("Test message")
        assert error.code == "APPLICATION_ERROR"


class TestConfigurationError:
    """Tests for ConfigurationError."""

    def test_configuration_error_has_stable_code(self) -> None:
        """ConfigurationError has CONFIGURATION_ERROR code."""
        error = ConfigurationError("Missing key")
        assert error.code == "CONFIGURATION_ERROR"
        assert "[CONFIGURATION_ERROR]" in str(error)


class TestInputMediaError:
    """Tests for InputMediaError."""

    def test_input_media_error_has_stable_code(self) -> None:
        """InputMediaError has INPUT_MEDIA_ERROR code."""
        error = InputMediaError("File not found")
        assert error.code == "INPUT_MEDIA_ERROR"


class TestDurationExceededError:
    """Tests for DurationExceededError."""

    def test_duration_exceeded_error_has_stable_code(self) -> None:
        """DurationExceededError has DURATION_EXCEEDED_ERROR code."""
        error = DurationExceededError("Too long")
        assert error.code == "DURATION_EXCEEDED_ERROR"


class TestFFmpegError:
    """Tests for FFmpegError."""

    def test_ffmpeg_error_has_stable_code(self) -> None:
        """FFmpegError has FFMPEG_ERROR code."""
        error = FFmpegError("Execution failed")
        assert error.code == "FFMPEG_ERROR"


class TestFFmpegNotFoundError:
    """Tests for FFmpegNotFoundError."""

    def test_ffmpeg_not_found_error_has_stable_code(self) -> None:
        """FFmpegNotFoundError has FFMPEG_ERROR code (inherits from FFmpegError)."""
        error = FFmpegNotFoundError()
        assert error.code == "FFMPEG_ERROR"
        assert "FFmpeg not found" in str(error)

    def test_ffmpeg_not_found_error_custom_message(self) -> None:
        """FFmpegNotFoundError accepts custom message."""
        error = FFmpegNotFoundError("Custom path error")
        assert "Custom path error" in str(error)


class TestProbeError:
    """Tests for ProbeError."""

    def test_probe_error_has_stable_code(self) -> None:
        """ProbeError has PROBE_ERROR code."""
        error = ProbeError("Probe failed")
        assert error.code == "PROBE_ERROR"


class TestAudioExtractionError:
    """Tests for AudioExtractionError."""

    def test_audio_extraction_error_has_stable_code(self) -> None:
        """AudioExtractionError has AUDIO_EXTRACTION_ERROR code."""
        error = AudioExtractionError("Extraction failed")
        assert error.code == "AUDIO_EXTRACTION_ERROR"


class TestMuxError:
    """Tests for MuxError."""

    def test_mux_error_has_stable_code(self) -> None:
        """MuxError has MUX_ERROR code."""
        error = MuxError("Muxing failed")
        assert error.code == "MUX_ERROR"


class TestGeminiError:
    """Tests for GeminiError."""

    def test_gemini_error_has_stable_code(self) -> None:
        """GeminiError has GEMINI_ERROR code."""
        error = GeminiError("API error")
        assert error.code == "GEMINI_ERROR"


class TestAuthenticationError:
    """Tests for AuthenticationError."""

    def test_authentication_error_inherits_gemini_code(self) -> None:
        """AuthenticationError inherits GEMINI_ERROR code."""
        error = AuthenticationError("Auth failed")
        assert error.code == "GEMINI_ERROR"


class TestInvalidModelError:
    """Tests for InvalidModelError."""

    def test_invalid_model_error_inherits_gemini_code(self) -> None:
        """InvalidModelError inherits GEMINI_ERROR code."""
        error = InvalidModelError("Model not found")
        assert error.code == "GEMINI_ERROR"


class TestRateLimitError:
    """Tests for RateLimitError."""

    def test_rate_limit_error_inherits_gemini_code(self) -> None:
        """RateLimitError inherits GEMINI_ERROR code."""
        error = RateLimitError("Rate limit exceeded")
        assert error.code == "GEMINI_ERROR"


class TestQuotaExceededError:
    """Tests for QuotaExceededError."""

    def test_quota_exceeded_error_inherits_gemini_code(self) -> None:
        """QuotaExceededError inherits GEMINI_ERROR code."""
        error = QuotaExceededError("Quota exceeded")
        assert error.code == "GEMINI_ERROR"


class TestSessionError:
    """Tests for SessionError."""

    def test_session_error_inherits_gemini_code(self) -> None:
        """SessionError inherits GEMINI_ERROR code."""
        error = SessionError("Session lost")
        assert error.code == "GEMINI_ERROR"


class TestConnectionErrorClass:
    """Tests for ConnectionError (Gemini subclass)."""

    def test_connection_error_inherits_gemini_code(self) -> None:
        """ConnectionError inherits GEMINI_ERROR code."""
        error = ConnectionError("Connection lost")
        assert error.code == "GEMINI_ERROR"


class TestInvalidAudioError:
    """Tests for InvalidAudioError."""

    def test_invalid_audio_error_has_stable_code(self) -> None:
        """InvalidAudioError has INVALID_AUDIO_ERROR code."""
        error = InvalidAudioError("Bad format")
        assert error.code == "INVALID_AUDIO_ERROR"


class TestOutputError:
    """Tests for OutputError."""

    def test_output_error_has_stable_code(self) -> None:
        """OutputError has OUTPUT_ERROR code."""
        error = OutputError("Write failed")
        assert error.code == "OUTPUT_ERROR"


class TestInternalError:
    """Tests for InternalError."""

    def test_internal_error_has_stable_code(self) -> None:
        """InternalError has INTERNAL_ERROR code."""
        error = InternalError("Unexpected error")
        assert error.code == "INTERNAL_ERROR"


class TestErrorHierarchy:
    """Tests for error class hierarchy."""

    def test_all_errors_are_application_errors(self) -> None:
        """All error classes are subclasses of ApplicationError."""
        errors = [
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
        ]
        for error_class in errors:
            assert issubclass(error_class, ApplicationError)

    def test_ffmpeg_not_found_is_ffmpeg_error(self) -> None:
        """FFmpegNotFoundError is a subclass of FFmpegError."""
        assert issubclass(FFmpegNotFoundError, FFmpegError)

    def test_authentication_error_is_gemini_error(self) -> None:
        """AuthenticationError is a subclass of GeminiError."""
        assert issubclass(AuthenticationError, GeminiError)
