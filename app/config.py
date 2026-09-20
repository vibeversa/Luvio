"""Application configuration loader and validation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from app.errors import ConfigurationError


def _load_dotenv(path: str = ".env") -> None:
    """Load key=value pairs from a .env file into os.environ."""
    import pathlib
    env_path = pathlib.Path(path)
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ[key] = value


_load_dotenv()


@dataclass(frozen=True)
class AppConfig:
    """Application configuration."""

    google_api_key: str
    max_duration_seconds: int = 1800
    chunk_ms: int = 100
    output_audio_bitrate: str = "128k"
    log_level: str = "INFO"


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    """Load and validate application configuration.

    Args:
        env: Environment mapping. If None, uses os.environ.

    Returns:
        Validated AppConfig instance.

    Raises:
        ConfigurationError: If required configuration is missing or invalid.
    """
    if env is None:
        env = os.environ

    # Get API key (required)
    api_key = env.get("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise ConfigurationError("GOOGLE_API_KEY is required but not set")

    # Get optional values with defaults
    max_duration_str = env.get("DUB_MAX_DURATION", "1800")
    chunk_ms_str = env.get("DUB_CHUNK_MS", "100")
    bitrate = env.get("DUB_OUTPUT_AUDIO_BITRATE", "128k").strip()
    log_level = env.get("DUB_LOG_LEVEL", "INFO").strip().upper()

    # Validate max_duration_seconds
    try:
        max_duration = int(max_duration_str)
    except ValueError:
        raise ConfigurationError(f"DUB_MAX_DURATION must be an integer, got: {max_duration_str}")

    if max_duration <= 0:
        raise ConfigurationError(f"DUB_MAX_DURATION must be positive, got: {max_duration}")

    # Validate chunk_ms
    try:
        chunk_ms = int(chunk_ms_str)
    except ValueError:
        raise ConfigurationError(f"DUB_CHUNK_MS must be an integer, got: {chunk_ms_str}")

    if chunk_ms <= 0:
        raise ConfigurationError(f"DUB_CHUNK_MS must be positive, got: {chunk_ms}")

    # Validate output_audio_bitrate
    if not bitrate:
        raise ConfigurationError("DUB_OUTPUT_AUDIO_BITRATE cannot be empty")

    # Validate log_level
    valid_log_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    if log_level not in valid_log_levels:
        raise ConfigurationError(
            f"DUB_LOG_LEVEL must be one of {valid_log_levels}, got: {log_level}"
        )

    return AppConfig(
        google_api_key=api_key,
        max_duration_seconds=max_duration,
        chunk_ms=chunk_ms,
        output_audio_bitrate=bitrate,
        log_level=log_level,
    )
