"""Application configuration loader and validation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from app.errors import ConfigurationError


def _load_dotenv(path: str = ".env") -> None:
    """Load key=value pairs from a .env file into os.environ.

    Never overrides a variable that is already set: real environment
    (CI, shell export) always wins over the file. The default path is
    resolved relative to the project root (parent of ``app/``) first,
    then the current working directory, so CLI behaviour does not depend
    on where it is invoked from.
    """
    import pathlib
    candidates: list[pathlib.Path] = []
    given = pathlib.Path(path)
    if given.is_absolute():
        candidates.append(given)
    else:
        project_root = pathlib.Path(__file__).resolve().parent.parent
        candidates.append(project_root / path)
        candidates.append(pathlib.Path.cwd() / path)
    for env_path in candidates:
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
            break


@dataclass(frozen=True)
class AppConfig:
    """Application configuration."""

    google_api_key: str
    google_api_keys: tuple[str, ...] = ()
    max_duration_seconds: int = 1800
    chunk_ms: int = 100
    output_audio_bitrate: str = "128k"
    log_level: str = "INFO"
    gemini_model: str = "gemini-3.5-live-translate-preview"
    source_language: str = "en"
    target_language: str = "fa"
    translation_model: str = "gemini-3.8-flash"
    translation_fallbacks: tuple[str, ...] = ("gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite")
    transcribe_model: str = "gemini-3.5-transcribe"
    transcribe_fallbacks: tuple[str, ...] = ("gemini-2.5-flash",)
    tts_model: str = "gemini-3.1-flash-tts-preview"
    tts_fallbacks: tuple[str, ...] = ("gemini-2.5-flash-preview-tts",)
    repair_model: str = "gemini-3.5-flash-lite"
    repair_fallbacks: tuple[str, ...] = ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash")
    gender: str = "auto"
    context: str = "auto"
    vocal_removal: str = "auto"
    mute_speech: bool = False
    bed_db: float = -28.0
    dialogue_db: float = 4.0
    subprocess_timeout: float = 3600.0


def _parse_list(val: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not val or not val.strip():
        return default
    parsed = tuple(item.strip() for item in val.split(",") if item.strip())
    return parsed if parsed else default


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
        _load_dotenv()
        env = os.environ

    # Get API keys (required): checks GOOGLE_API_KEYS and GOOGLE_API_KEY
    raw_pool = env.get("GOOGLE_API_KEYS", "").strip()
    raw_single = env.get("GOOGLE_API_KEY", "").strip()

    parsed_keys: list[str] = []
    for raw in (raw_pool, raw_single):
        if raw:
            for k in raw.split(","):
                k = k.strip()
                if k and k not in parsed_keys:
                    parsed_keys.append(k)

    if not parsed_keys:
        raise ConfigurationError("GOOGLE_API_KEY is required but not set")

    api_key = parsed_keys[0]
    api_keys = tuple(parsed_keys)

    # Get optional values with defaults
    max_duration_str = env.get("DUB_MAX_DURATION", "1800")
    chunk_ms_str = env.get("DUB_CHUNK_MS", "100")
    bitrate = env.get("DUB_OUTPUT_AUDIO_BITRATE", "128k").strip()
    log_level = env.get("DUB_LOG_LEVEL", "INFO").strip().upper()
    gemini_model = env.get("DUB_GEMINI_MODEL", "gemini-3.5-live-translate-preview").strip()
    source_language = env.get("DUB_SOURCE_LANGUAGE", "en").strip().lower()
    target_language = env.get("DUB_TARGET_LANGUAGE", "fa").strip().lower()

    translation_model = env.get("DUB_TRANSLATION_MODEL", "gemini-3.8-flash").strip()
    translation_fallbacks = _parse_list(
        env.get("DUB_TRANSLATION_FALLBACKS", ""),
        ("gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"),
    )

    transcribe_model = env.get("DUB_TRANSCRIBE_MODEL", "gemini-3.5-transcribe").strip()
    transcribe_fallbacks = _parse_list(
        env.get("DUB_TRANSCRIBE_FALLBACKS", ""),
        ("gemini-2.5-flash",),
    )

    tts_model = env.get("DUB_TTS_MODEL", "gemini-3.1-flash-tts-preview").strip()
    tts_fallbacks = _parse_list(
        env.get("DUB_TTS_FALLBACKS", ""),
        ("gemini-2.5-flash-preview-tts",),
    )

    repair_model = env.get("DUB_REPAIR_MODEL", "gemini-3.5-flash-lite").strip()
    repair_fallbacks = _parse_list(
        env.get("DUB_REPAIR_FALLBACKS", ""),
        ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash"),
    )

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

    if not gemini_model:
        raise ConfigurationError("DUB_GEMINI_MODEL cannot be empty")

    if not source_language:
        raise ConfigurationError("DUB_SOURCE_LANGUAGE cannot be empty")

    if not target_language:
        raise ConfigurationError("DUB_TARGET_LANGUAGE cannot be empty")

    if not translation_model:
        raise ConfigurationError("DUB_TRANSLATION_MODEL cannot be empty")

    if not transcribe_model:
        raise ConfigurationError("DUB_TRANSCRIBE_MODEL cannot be empty")

    if not tts_model:
        raise ConfigurationError("DUB_TTS_MODEL cannot be empty")

    if not repair_model:
        raise ConfigurationError("DUB_REPAIR_MODEL cannot be empty")

    gender = env.get("DUB_GENDER", "auto").strip().lower()
    if gender not in ("auto", "male", "female"):
        gender = "auto"

    context = env.get("DUB_CONTEXT", "auto").strip().lower()
    vocal_removal = env.get("DUB_VOCAL_REMOVAL", "auto").strip().lower()
    mute_speech = env.get("DUB_MUTE_SPEECH", "false").strip().lower() in ("true", "1", "yes")

    try:
        bed_db = float(env.get("DUB_BED_DB", "-28.0"))
    except ValueError:
        bed_db = -28.0

    try:
        dialogue_db = float(env.get("DUB_DIALOGUE_DB", "4.0"))
    except ValueError:
        dialogue_db = 4.0

    try:
        subprocess_timeout = float(env.get("DUB_SUBPROCESS_TIMEOUT", "3600.0"))
    except ValueError:
        subprocess_timeout = 3600.0

    return AppConfig(
        google_api_key=api_key,
        google_api_keys=api_keys,
        max_duration_seconds=max_duration,
        chunk_ms=chunk_ms,
        output_audio_bitrate=bitrate,
        log_level=log_level,
        gemini_model=gemini_model,
        source_language=source_language,
        target_language=target_language,
        translation_model=translation_model,
        translation_fallbacks=translation_fallbacks,
        transcribe_model=transcribe_model,
        transcribe_fallbacks=transcribe_fallbacks,
        tts_model=tts_model,
        tts_fallbacks=tts_fallbacks,
        repair_model=repair_model,
        repair_fallbacks=repair_fallbacks,
        gender=gender,
        context=context,
        vocal_removal=vocal_removal,
        mute_speech=mute_speech,
        bed_db=bed_db,
        dialogue_db=dialogue_db,
        subprocess_timeout=subprocess_timeout,
    )
