"""Unit tests for configuration loading and validation."""

import pytest

from app.config import load_config
from app.errors import ConfigurationError


class TestLoadConfig:
    """Tests for load_config function."""

    def test_missing_api_key_raises_configuration_error(self) -> None:
        """Missing GOOGLE_API_KEY raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({})
        assert "GOOGLE_API_KEY" in str(exc_info.value)
        assert exc_info.value.code == "CONFIGURATION_ERROR"

    def test_empty_api_key_raises_configuration_error(self) -> None:
        """Empty GOOGLE_API_KEY raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": ""})
        assert "GOOGLE_API_KEY" in str(exc_info.value)

    def test_whitespace_only_api_key_raises_configuration_error(self) -> None:
        """Whitespace-only GOOGLE_API_KEY raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "   "})
        assert "GOOGLE_API_KEY" in str(exc_info.value)

    def test_valid_api_key_returns_config(self) -> None:
        """Valid API key returns AppConfig with defaults."""
        config = load_config({"GOOGLE_API_KEY": "test-key-123"})
        assert config.google_api_key == "test-key-123"
        assert config.max_duration_seconds == 1800
        assert config.chunk_ms == 100
        assert config.output_audio_bitrate == "128k"
        assert config.log_level == "INFO"

    def test_defaults_applied_when_optional_absent(self) -> None:
        """Default values applied when optional env vars are absent."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.max_duration_seconds == 1800
        assert config.chunk_ms == 100
        assert config.output_audio_bitrate == "128k"
        assert config.log_level == "INFO"
        assert config.cookies_path == ""
        assert config.cookies_from_browser == ""

    def test_cookies_settings_loaded(self) -> None:
        """Cookies path and browser options are parsed from environment."""
        config = load_config(
            {
                "GOOGLE_API_KEY": "test-key",
                "DUB_COOKIES_PATH": "/path/to/cookies.txt",
                "DUB_COOKIES_FROM_BROWSER": "chrome",
            }
        )
        assert config.cookies_path == "/path/to/cookies.txt"
        assert config.cookies_from_browser == "chrome"

    def test_custom_values_from_env(self) -> None:
        """Custom values loaded from environment."""
        env = {
            "GOOGLE_API_KEY": "test-key",
            "DUB_MAX_DURATION": "3600",
            "DUB_CHUNK_MS": "200",
            "DUB_OUTPUT_AUDIO_BITRATE": "192k",
            "DUB_LOG_LEVEL": "DEBUG",
        }
        config = load_config(env)
        assert config.max_duration_seconds == 3600
        assert config.chunk_ms == 200
        assert config.output_audio_bitrate == "192k"
        assert config.log_level == "DEBUG"

    def test_invalid_max_duration_raises_error(self) -> None:
        """Non-positive max duration raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_MAX_DURATION": "0"})
        assert "DUB_MAX_DURATION" in str(exc_info.value)

        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_MAX_DURATION": "-100"})
        assert "DUB_MAX_DURATION" in str(exc_info.value)

    def test_invalid_chunk_ms_raises_error(self) -> None:
        """Non-positive chunk ms raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_CHUNK_MS": "0"})
        assert "DUB_CHUNK_MS" in str(exc_info.value)

        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_CHUNK_MS": "-50"})
        assert "DUB_CHUNK_MS" in str(exc_info.value)

    def test_invalid_bitrate_raises_error(self) -> None:
        """Empty output bitrate raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_OUTPUT_AUDIO_BITRATE": ""})
        assert "DUB_OUTPUT_AUDIO_BITRATE" in str(exc_info.value)

    def test_invalid_log_level_raises_error(self) -> None:
        """Invalid log level raises ConfigurationError."""
        with pytest.raises(ConfigurationError) as exc_info:
            load_config({"GOOGLE_API_KEY": "test-key", "DUB_LOG_LEVEL": "INVALID"})
        assert "DUB_LOG_LEVEL" in str(exc_info.value)

    def test_log_level_case_insensitive(self) -> None:
        """Log level is case insensitive."""
        config = load_config({"GOOGLE_API_KEY": "test-key", "DUB_LOG_LEVEL": "debug"})
        assert config.log_level == "DEBUG"

    def test_appconfig_is_frozen(self) -> None:
        """AppConfig is frozen (immutable)."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        with pytest.raises(AttributeError):
            config.google_api_key = "new-key"  # type: ignore[misc]

    def test_comma_separated_google_api_key_loads_pool(self) -> None:
        """Comma-separated GOOGLE_API_KEY populates google_api_keys pool."""
        config = load_config({"GOOGLE_API_KEY": "key1, key2, key3"})
        assert config.google_api_key == "key1"
        assert config.google_api_keys == ("key1", "key2", "key3")

    def test_google_api_keys_env_var_populates_pool(self) -> None:
        """GOOGLE_API_KEYS environment variable populates google_api_keys pool."""
        config = load_config({"GOOGLE_API_KEYS": "pool1, pool2", "GOOGLE_API_KEY": "single1"})
        assert config.google_api_key == "pool1"
        assert config.google_api_keys == ("pool1", "pool2", "single1")


class TestAppConfigDefaults:
    """Tests for AppConfig default values."""

    def test_default_max_duration(self) -> None:
        """Default max_duration_seconds is 1800."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.max_duration_seconds == 1800

    def test_default_chunk_ms(self) -> None:
        """Default chunk_ms is 100."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.chunk_ms == 100

    def test_default_bitrate(self) -> None:
        """Default output_audio_bitrate is '128k'."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.output_audio_bitrate == "128k"

    def test_default_log_level(self) -> None:
        """Default log_level is INFO."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.log_level == "INFO"

    def test_default_bed_and_dialogue_db(self) -> None:
        """Default bed_db is -28.0 and dialogue_db is 4.0."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.bed_db == -28.0
        assert config.dialogue_db == 4.0

    def test_custom_bed_and_dialogue_db(self) -> None:
        """Custom bed_db and dialogue_db can be loaded from env."""
        config = load_config(
            {
                "GOOGLE_API_KEY": "test-key",
                "DUB_BED_DB": "-35.5",
                "DUB_DIALOGUE_DB": "6.0",
            }
        )
        assert config.bed_db == -35.5
        assert config.dialogue_db == 6.0

    def test_default_subprocess_timeout(self) -> None:
        """Default subprocess_timeout is 3600.0."""
        config = load_config({"GOOGLE_API_KEY": "test-key"})
        assert config.subprocess_timeout == 3600.0

    def test_custom_subprocess_timeout(self) -> None:
        """Custom DUB_SUBPROCESS_TIMEOUT is loaded."""
        config = load_config(
            {
                "GOOGLE_API_KEY": "test-key",
                "DUB_SUBPROCESS_TIMEOUT": "7200",
            }
        )
        assert config.subprocess_timeout == 7200.0

    def test_import_has_no_dotenv_side_effect(self, monkeypatch) -> None:
        """import app.config should not write into os.environ."""
        import importlib
        import os

        import app.config

        monkeypatch.delenv("SOME_TEST_ENV_VAR", raising=False)
        importlib.reload(app.config)
        assert "SOME_TEST_ENV_VAR" not in os.environ
