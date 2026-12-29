"""Application configuration loader and validation."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from app.errors import ConfigurationError
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_STT_FALLBACKS,
    DEFAULT_BATCH_STT_MODEL,
    DEFAULT_BATCH_TTS_FALLBACKS,
    DEFAULT_BATCH_TTS_MODEL,
    DEFAULT_LIVE_STT_FALLBACKS,
    DEFAULT_LIVE_STT_MODEL,
    DEFAULT_LIVE_TRANSLATE_FALLBACKS,
    DEFAULT_LIVE_TRANSLATE_MODEL,
    DEFAULT_LIVE_TTS_FALLBACKS,
    DEFAULT_LIVE_TTS_MODEL,
    DEFAULT_REPAIR_FALLBACKS,
    DEFAULT_REPAIR_MODEL,
    DEFAULT_TRANSLATION_FALLBACKS,
    DEFAULT_TRANSLATION_MODEL,
)

VALID_PIPELINE_MODES: tuple[str, ...] = ("regular", "live_segmented", "live_translate")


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
        from app.util.paths import get_default_env_path, is_frozen

        if path == ".env":
            candidates.append(get_default_env_path())
            if is_frozen():
                candidates.append(pathlib.Path.cwd() / path)
        else:
            project_root = pathlib.Path(__file__).resolve().parent.parent
            candidates.append(project_root / path)
        if not is_frozen():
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
    pipeline_mode: str = "regular"
    gemini_model: str = DEFAULT_LIVE_TRANSLATE_MODEL
    live_translate_fallbacks: tuple[str, ...] = DEFAULT_LIVE_TRANSLATE_FALLBACKS
    source_language: str = "en"
    target_language: str = "fa"
    translation_model: str = DEFAULT_TRANSLATION_MODEL
    translation_fallbacks: tuple[str, ...] = DEFAULT_TRANSLATION_FALLBACKS
    transcribe_model: str = DEFAULT_BATCH_STT_MODEL
    transcribe_fallbacks: tuple[str, ...] = DEFAULT_BATCH_STT_FALLBACKS
    live_transcribe_model: str = DEFAULT_LIVE_STT_MODEL
    live_transcribe_fallbacks: tuple[str, ...] = DEFAULT_LIVE_STT_FALLBACKS
    tts_model: str = DEFAULT_BATCH_TTS_MODEL
    tts_fallbacks: tuple[str, ...] = DEFAULT_BATCH_TTS_FALLBACKS
    live_tts_model: str = DEFAULT_LIVE_TTS_MODEL
    live_tts_fallbacks: tuple[str, ...] = DEFAULT_LIVE_TTS_FALLBACKS
    repair_model: str = DEFAULT_REPAIR_MODEL
    repair_fallbacks: tuple[str, ...] = DEFAULT_REPAIR_FALLBACKS
    gender: str = "auto"
    context: str = "auto"
    vocal_removal: str = "auto"
    mute_speech: bool = False
    bed_db: float = -28.0
    dialogue_db: float = 4.0
    subprocess_timeout: float = 3600.0
    default_voice: str = "fa-narrator-01"
    cookies_path: str = ""
    cookies_from_browser: str = ""


# Keys the Studio Settings screen is allowed to read and persist back to .env.
# Deliberately excludes every secret (GOOGLE_API_KEY / GOOGLE_API_KEYS) and the
# legacy live-session knobs, so a settings write can never leak or clobber them.
SETTABLE_ENV_KEYS: tuple[str, ...] = (
    "DUB_PIPELINE_MODE",
    "DUB_TRANSCRIBE_MODEL",
    "DUB_TRANSCRIBE_FALLBACKS",
    "DUB_LIVE_TRANSCRIBE_MODEL",
    "DUB_LIVE_TRANSCRIBE_FALLBACKS",
    "DUB_TRANSLATION_MODEL",
    "DUB_TRANSLATION_FALLBACKS",
    "DUB_TTS_MODEL",
    "DUB_TTS_FALLBACKS",
    "DUB_LIVE_TTS_MODEL",
    "DUB_LIVE_TTS_FALLBACKS",
    "DUB_GEMINI_MODEL",
    "DUB_LIVE_TRANSLATE_FALLBACKS",
    "DUB_REPAIR_MODEL",
    "DUB_REPAIR_FALLBACKS",
    "DUB_MAX_DURATION",
    "DUB_CHUNK_MS",
    "DUB_OUTPUT_AUDIO_BITRATE",
    "DUB_SUBPROCESS_TIMEOUT",
    "DUB_LOG_LEVEL",
    "DUB_SOURCE_LANGUAGE",
    "DUB_TARGET_LANGUAGE",
    "DUB_VOICE",
    "DUB_GENDER",
    "DUB_CONTEXT",
    "DUB_VOCAL_REMOVAL",
    "DUB_MUTE_SPEECH",
    "DUB_BED_DB",
    "DUB_DIALOGUE_DB",
    "DUB_COOKIES_PATH",
    "DUB_COOKIES_FROM_BROWSER",
)

# Config field -> env key. Drives both the settings payload and the .env write.
SETTABLE_FIELDS: dict[str, str] = {
    "pipeline_mode": "DUB_PIPELINE_MODE",
    "transcribe_model": "DUB_TRANSCRIBE_MODEL",
    "transcribe_fallbacks": "DUB_TRANSCRIBE_FALLBACKS",
    "live_transcribe_model": "DUB_LIVE_TRANSCRIBE_MODEL",
    "live_transcribe_fallbacks": "DUB_LIVE_TRANSCRIBE_FALLBACKS",
    "translation_model": "DUB_TRANSLATION_MODEL",
    "translation_fallbacks": "DUB_TRANSLATION_FALLBACKS",
    "tts_model": "DUB_TTS_MODEL",
    "tts_fallbacks": "DUB_TTS_FALLBACKS",
    "live_tts_model": "DUB_LIVE_TTS_MODEL",
    "live_tts_fallbacks": "DUB_LIVE_TTS_FALLBACKS",
    "gemini_model": "DUB_GEMINI_MODEL",
    "live_translate_fallbacks": "DUB_LIVE_TRANSLATE_FALLBACKS",
    "repair_model": "DUB_REPAIR_MODEL",
    "repair_fallbacks": "DUB_REPAIR_FALLBACKS",
    "max_duration_seconds": "DUB_MAX_DURATION",
    "chunk_ms": "DUB_CHUNK_MS",
    "output_audio_bitrate": "DUB_OUTPUT_AUDIO_BITRATE",
    "subprocess_timeout": "DUB_SUBPROCESS_TIMEOUT",
    "log_level": "DUB_LOG_LEVEL",
    "source_language": "DUB_SOURCE_LANGUAGE",
    "target_language": "DUB_TARGET_LANGUAGE",
    "default_voice": "DUB_VOICE",
    "gender": "DUB_GENDER",
    "context": "DUB_CONTEXT",
    "vocal_removal": "DUB_VOCAL_REMOVAL",
    "mute_speech": "DUB_MUTE_SPEECH",
    "bed_db": "DUB_BED_DB",
    "dialogue_db": "DUB_DIALOGUE_DB",
    "cookies_path": "DUB_COOKIES_PATH",
    "cookies_from_browser": "DUB_COOKIES_FROM_BROWSER",
}

_BOOL_FIELDS = {"mute_speech"}
_LIST_FIELDS = {
    "transcribe_fallbacks",
    "live_transcribe_fallbacks",
    "translation_fallbacks",
    "tts_fallbacks",
    "live_tts_fallbacks",
    "live_translate_fallbacks",
    "repair_fallbacks",
}


def serialize_env_value(field: str, value: object) -> str:
    """Render a config field value as the string that belongs in .env."""
    if field in _LIST_FIELDS:
        if isinstance(value, (list, tuple)):
            return ",".join(str(v).strip() for v in value if str(v).strip())
        return str(value).strip()
    if field in _BOOL_FIELDS:
        if isinstance(value, str):
            return "true" if value.strip().lower() in ("true", "1", "yes") else "false"
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    return str(value)


#: Upper bound for a user-supplied Google API key accepted by local validation.
#: Google API keys are normally ~39 characters; 512 leaves ample headroom for
#: future token formats while preventing oversized values from entering `.env`.
MAX_GOOGLE_API_KEY_LENGTH = 512


def validate_google_api_key(raw: str) -> str:
    """Validate and normalize a user-supplied Google API key without echoing it.

    Performs local syntactic validation only; does not make external API calls.
    Raises ``ConfigurationError`` with a redacted message on invalid input.
    """
    if not isinstance(raw, str):
        raise ConfigurationError("Google API key must be a string")
    cleaned = raw.strip()
    if not cleaned:
        raise ConfigurationError("Google API key cannot be empty")
    if len(cleaned) > MAX_GOOGLE_API_KEY_LENGTH:
        raise ConfigurationError(f"Google API key exceeds maximum length of {MAX_GOOGLE_API_KEY_LENGTH} characters")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ConfigurationError("Google API key must not contain whitespace or control characters")
    if any(ch in cleaned for ch in ("=", '"', "'")):
        raise ConfigurationError("Google API key contains invalid characters")
    return cleaned


def _write_env_atomic(target: Path, content: str) -> None:
    """Atomically write ``content`` to ``target`` with restrictive POSIX permissions."""
    import tempfile

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def update_env_file(updates: Mapping[str, str], path: str | Path = ".env") -> Path:
    """Persist ``updates`` into a .env file, preserving comments and unrelated keys.

    Only keys present in ``updates`` are touched. Existing values are replaced in
    place; keys not yet present are appended in a trailing block. The file is
    created if missing. Values are written verbatim (the caller has already
    validated them), and any existing key the caller does not mention is left
    exactly as it was, including secrets.
    """
    target = Path(path)
    if not target.is_absolute():
        if str(path) == ".env":
            from app.util.paths import get_default_env_path

            target = get_default_env_path()
        else:
            project_root = Path(__file__).resolve().parent.parent
            target = project_root / target

    existing_lines: list[str] = []
    if target.exists():
        existing_lines = target.read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    out: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                continue
        out.append(line)

    if remaining:
        # Separate appended settings from any trailing comment block.
        while out and not out[-1].strip():
            out.pop()
        if out:
            out.append("")
        out.append("# --- updated from Luvio Studio Settings ---")
        for key in SETTABLE_ENV_KEYS:
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
        for key, value in remaining.items():
            out.append(f"{key}={value}")

    _write_env_atomic(target, "\n".join(out).rstrip() + "\n")
    return target


def _parse_list(val: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not val or not val.strip():
        return default
    parsed = tuple(item.strip() for item in val.split(",") if item.strip())
    return parsed if parsed else default


def load_config(env: Mapping[str, str] | None = None, *, require_api_key: bool = True) -> AppConfig:
    """Load and validate application configuration.

    Args:
        env: Environment mapping. If None, uses os.environ.
        require_api_key: When True (default), raises ``ConfigurationError`` if
            neither ``GOOGLE_API_KEY`` nor ``GOOGLE_API_KEYS`` is set. Desktop
            startup passes ``False`` so users can configure the key in Settings.

    Returns:
        Validated AppConfig instance.

    Raises:
        ConfigurationError: If required configuration is missing or invalid.
    """
    if env is None:
        _load_dotenv()
        env = os.environ

    # Get API keys (required unless deferred by Desktop first-launch mode)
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
        if require_api_key:
            raise ConfigurationError("GOOGLE_API_KEY is required but not set")
        api_key = ""
        api_keys: tuple[str, ...] = ()
    else:
        api_key = parsed_keys[0]
        api_keys = tuple(parsed_keys)

    # Get optional values with defaults
    max_duration_str = env.get("DUB_MAX_DURATION", "1800")
    chunk_ms_str = env.get("DUB_CHUNK_MS", "100")
    bitrate = env.get("DUB_OUTPUT_AUDIO_BITRATE", "128k").strip()
    log_level = env.get("DUB_LOG_LEVEL", "INFO").strip().upper()
    pipeline_mode = env.get("DUB_PIPELINE_MODE", "regular").strip().lower()
    if pipeline_mode not in VALID_PIPELINE_MODES:
        raise ConfigurationError(f"DUB_PIPELINE_MODE must be one of {VALID_PIPELINE_MODES}, got: {pipeline_mode}")
    gemini_model = env.get("DUB_GEMINI_MODEL", DEFAULT_LIVE_TRANSLATE_MODEL).strip()
    live_translate_fallbacks = _parse_list(
        env.get("DUB_LIVE_TRANSLATE_FALLBACKS", ""),
        DEFAULT_LIVE_TRANSLATE_FALLBACKS,
    )
    source_language = env.get("DUB_SOURCE_LANGUAGE", "en").strip().lower()
    target_language = env.get("DUB_TARGET_LANGUAGE", "fa").strip().lower()

    translation_model = env.get("DUB_TRANSLATION_MODEL", DEFAULT_TRANSLATION_MODEL).strip()
    translation_fallbacks = _parse_list(
        env.get("DUB_TRANSLATION_FALLBACKS", ""),
        DEFAULT_TRANSLATION_FALLBACKS,
    )

    transcribe_model = env.get("DUB_TRANSCRIBE_MODEL", DEFAULT_BATCH_STT_MODEL).strip()
    transcribe_fallbacks = _parse_list(
        env.get("DUB_TRANSCRIBE_FALLBACKS", ""),
        DEFAULT_BATCH_STT_FALLBACKS,
    )

    live_transcribe_model = env.get("DUB_LIVE_TRANSCRIBE_MODEL", DEFAULT_LIVE_STT_MODEL).strip()
    live_transcribe_fallbacks = _parse_list(
        env.get("DUB_LIVE_TRANSCRIBE_FALLBACKS", ""),
        DEFAULT_LIVE_STT_FALLBACKS,
    )

    tts_model = env.get("DUB_TTS_MODEL", DEFAULT_BATCH_TTS_MODEL).strip()
    tts_fallbacks = _parse_list(
        env.get("DUB_TTS_FALLBACKS", ""),
        DEFAULT_BATCH_TTS_FALLBACKS,
    )

    live_tts_model = env.get("DUB_LIVE_TTS_MODEL", DEFAULT_LIVE_TTS_MODEL).strip()
    live_tts_fallbacks = _parse_list(
        env.get("DUB_LIVE_TTS_FALLBACKS", ""),
        DEFAULT_LIVE_TTS_FALLBACKS,
    )

    repair_model = env.get("DUB_REPAIR_MODEL", DEFAULT_REPAIR_MODEL).strip()
    repair_fallbacks = _parse_list(
        env.get("DUB_REPAIR_FALLBACKS", ""),
        DEFAULT_REPAIR_FALLBACKS,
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
        raise ConfigurationError(f"DUB_LOG_LEVEL must be one of {valid_log_levels}, got: {log_level}")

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

    default_voice = env.get("DUB_VOICE", "fa-narrator-01").strip() or "fa-narrator-01"
    cookies_path = env.get("DUB_COOKIES_PATH", "").strip() or env.get("DUB_COOKIES_FILE", "").strip()
    cookies_from_browser = env.get("DUB_COOKIES_FROM_BROWSER", "").strip() or env.get("DUB_COOKIES_BROWSER", "").strip()

    return AppConfig(
        google_api_key=api_key,
        google_api_keys=api_keys,
        max_duration_seconds=max_duration,
        chunk_ms=chunk_ms,
        output_audio_bitrate=bitrate,
        log_level=log_level,
        pipeline_mode=pipeline_mode,
        gemini_model=gemini_model,
        live_translate_fallbacks=live_translate_fallbacks,
        source_language=source_language,
        target_language=target_language,
        translation_model=translation_model,
        translation_fallbacks=translation_fallbacks,
        transcribe_model=transcribe_model,
        transcribe_fallbacks=transcribe_fallbacks,
        live_transcribe_model=live_transcribe_model,
        live_transcribe_fallbacks=live_transcribe_fallbacks,
        tts_model=tts_model,
        tts_fallbacks=tts_fallbacks,
        live_tts_model=live_tts_model,
        live_tts_fallbacks=live_tts_fallbacks,
        repair_model=repair_model,
        repair_fallbacks=repair_fallbacks,
        gender=gender,
        context=context,
        vocal_removal=vocal_removal,
        mute_speech=mute_speech,
        bed_db=bed_db,
        dialogue_db=dialogue_db,
        subprocess_timeout=subprocess_timeout,
        default_voice=default_voice,
        cookies_path=cookies_path,
        cookies_from_browser=cookies_from_browser,
    )
