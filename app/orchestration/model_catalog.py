"""Single source of truth for Gemini model metadata, capabilities, and chains.

All pipeline defaults, fallback chains, capability flags, API surface metadata,
reference AI Studio quota snapshots, and deprecated-ID remappings live here.
Reference quotas are distinct from live runtime usage counters.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

UNLIMITED_RPD_SENTINEL = 10**9

DEFAULT_API_SURFACE = "developer_api"
SUPPORTED_API_SURFACES = ("developer_api", "vertex_agent_platform")


@dataclass(frozen=True)
class ModelSpec:
    """Authoritative metadata for a single model ID."""

    model_id: str
    display_name: str
    category: str
    api_surface: str = DEFAULT_API_SURFACE
    rpm: int = 0
    tpm: int = 0
    rpd: int = 0
    rpm_unlimited: bool = False
    tpm_unspecified: bool = False
    rpd_unlimited: bool = False
    supports_json_schema: bool = False
    supports_audio_input: bool = False
    supports_audio_output: bool = False
    supports_word_timestamps: bool = False
    supports_live_streaming: bool = False
    supports_speech_config: bool = False
    supports_thinking_level: bool = False
    deprecated: bool = False
    replacement_id: str | None = None
    estimated_cost_tier: str = "standard"
    notes: str = ""

    @property
    def is_tts_only(self) -> bool:
        """True when a model is dedicated audio synthesis (not general text/JSON)."""
        return self.supports_audio_output and not self.supports_json_schema and not self.supports_live_streaming


# ---------------------------------------------------------------------------
# Ordered capability-separated chains (primary = index 0, fallbacks = [1:])
# ---------------------------------------------------------------------------

MAIN_TRANSLATION_CHAIN: tuple[str, ...] = (
    "gemini-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)

SMALL_TASK_CHAIN: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
)

BATCH_STT_CHAIN: tuple[str, ...] = (
    "gemini-3.5-transcribe",
    "gemini-transcribe-1",
)

LIVE_STT_CHAIN: tuple[str, ...] = (
    "gemini-transcribe-live-1",
    "gemini-3.5-transcribe-live",
)

BATCH_TTS_CHAIN: tuple[str, ...] = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
)

LIVE_TTS_CHAIN: tuple[str, ...] = (
    "gemini-4-live",
    "gemini-3.8-live",
    "gemini-3.8-live-extended-thinking",
    "gemini-2.5-flash-native-audio-latest",
    "gemini-3.1-flash-live-preview",
)

LIVE_TRANSLATE_CHAIN: tuple[str, ...] = (
    "gemini-4-live-translate",
    "gemini-3.5-live-translate-preview",
)

# Derived defaults — callers must import these rather than duplicating strings.
DEFAULT_TRANSLATION_MODEL: str = MAIN_TRANSLATION_CHAIN[0]
DEFAULT_TRANSLATION_FALLBACKS: tuple[str, ...] = MAIN_TRANSLATION_CHAIN[1:]

DEFAULT_SMALL_TASK_MODEL: str = SMALL_TASK_CHAIN[0]
DEFAULT_SMALL_TASK_FALLBACKS: tuple[str, ...] = SMALL_TASK_CHAIN[1:]
DEFAULT_REPAIR_MODEL: str = DEFAULT_SMALL_TASK_MODEL
DEFAULT_REPAIR_FALLBACKS: tuple[str, ...] = DEFAULT_SMALL_TASK_FALLBACKS
DEFAULT_CLASSIFIER_MODEL: str = DEFAULT_SMALL_TASK_MODEL
DEFAULT_VOICE_DETECT_MODEL: str = DEFAULT_SMALL_TASK_MODEL

DEFAULT_BATCH_STT_MODEL: str = BATCH_STT_CHAIN[0]
DEFAULT_BATCH_STT_FALLBACKS: tuple[str, ...] = BATCH_STT_CHAIN[1:]

DEFAULT_LIVE_STT_MODEL: str = LIVE_STT_CHAIN[0]
DEFAULT_LIVE_STT_FALLBACKS: tuple[str, ...] = LIVE_STT_CHAIN[1:]

DEFAULT_BATCH_TTS_MODEL: str = BATCH_TTS_CHAIN[0]
DEFAULT_BATCH_TTS_FALLBACKS: tuple[str, ...] = BATCH_TTS_CHAIN[1:]

DEFAULT_LIVE_TTS_MODEL: str = LIVE_TTS_CHAIN[0]
DEFAULT_LIVE_TTS_FALLBACKS: tuple[str, ...] = LIVE_TTS_CHAIN[1:]

DEFAULT_LIVE_TRANSLATE_MODEL: str = LIVE_TRANSLATE_CHAIN[0]
DEFAULT_LIVE_TRANSLATE_FALLBACKS: tuple[str, ...] = LIVE_TRANSLATE_CHAIN[1:]

# Phase 0 runtime feature gate: utterance-level Live STT cannot supply
# word-level timestamps for segmentation/alignment. Keep batch STT unless
# a live probe explicitly enables word-timestamp Live STT.
LIVE_STT_HAS_WORD_TIMESTAMPS: bool = False

# Map retired/preview model IDs to their active replacements when resuming old
# manifests. Entries here are applied only via resolve_model_id() so callers
# can still inspect raw recorded history.
DEPRECATED_MODEL_REMAP: dict[str, str] = {
    "gemini-3.5-flash": "gemini-3.8-flash",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
}

# ---------------------------------------------------------------------------
# Catalog (reference snapshot from docs/google-ai-studio-models.md, 2026-12-26)
# ---------------------------------------------------------------------------

MODEL_SPECS: dict[str, ModelSpec] = {
    # --- Batch STT ---
    "gemini-3.5-transcribe": ModelSpec(
        model_id="gemini-3.5-transcribe",
        display_name="Gemini 3.5 Transcribe",
        category="Live API",
        rpm=3,
        tpm=10_000,
        rpd=25,
        supports_audio_input=True,
        supports_word_timestamps=True,
        estimated_cost_tier="standard",
    ),
    "gemini-transcribe-1": ModelSpec(
        model_id="gemini-transcribe-1",
        display_name="Gemini Transcribe 1",
        category="Live API",
        rpm=30,
        tpm=100_000,
        rpd=300,
        supports_audio_input=True,
        supports_word_timestamps=True,
        estimated_cost_tier="low",
    ),
    # --- Live STT (utterance-level streaming; not for word-level alignment) ---
    "gemini-transcribe-live-1": ModelSpec(
        model_id="gemini-transcribe-live-1",
        display_name="Gemini Transcribe Live 1",
        category="Live API",
        rpm=0,
        tpm=50_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_word_timestamps=False,
        supports_live_streaming=True,
        estimated_cost_tier="live_streaming",
        notes="Utterance-level timestamps only; verify in Phase 0.",
    ),
    "gemini-3.5-transcribe-live": ModelSpec(
        model_id="gemini-3.5-transcribe-live",
        display_name="Gemini 3.5 Transcribe Live",
        category="Live API",
        rpm=0,
        tpm=20_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_word_timestamps=False,
        supports_live_streaming=True,
        estimated_cost_tier="live_streaming",
    ),
    # --- Main Translation & Text Generation ---
    "gemini-helium": ModelSpec(
        model_id="gemini-helium",
        display_name="Gemini Helium",
        category="Text generation",
        rpm=5,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        supports_thinking_level=True,
        estimated_cost_tier="standard",
        notes="Use thinking_level explicitly; do not send thinking_budget or custom temperature/top_p.",
    ),
    "gemini-4-hydrogen": ModelSpec(
        model_id="gemini-4-hydrogen",
        display_name="Gemini 4 Hydrogen",
        category="Text generation",
        rpm=5,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="standard",
    ),
    "gemini-3.8-flash": ModelSpec(
        model_id="gemini-3.8-flash",
        display_name="Gemini 3.8 Flash",
        category="Text generation",
        rpm=5,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="standard",
    ),
    "gemini-3.6-flash": ModelSpec(
        model_id="gemini-3.6-flash",
        display_name="Gemini 3.6 Flash",
        category="Text generation",
        rpm=5,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="standard",
    ),
    "gemini-3-flash-preview": ModelSpec(
        model_id="gemini-3-flash-preview",
        display_name="Gemini 3 Flash",
        category="Text generation",
        rpm=5,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="standard",
    ),
    # --- Small Tasks / High-RPD Text & Audio Analysis ---
    "gemini-3.5-flash-lite": ModelSpec(
        model_id="gemini-3.5-flash-lite",
        display_name="Gemini 3.5 Flash Lite",
        category="Text generation",
        rpm=15,
        tpm=250_000,
        rpd=500,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="low",
    ),
    "gemini-3.1-flash-lite": ModelSpec(
        model_id="gemini-3.1-flash-lite",
        display_name="Gemini 3.1 Flash Lite",
        category="Text generation",
        rpm=15,
        tpm=250_000,
        rpd=500,
        supports_json_schema=True,
        supports_audio_input=True,
        estimated_cost_tier="low",
    ),
    "gemini-2.5-flash-lite": ModelSpec(
        model_id="gemini-2.5-flash-lite",
        display_name="Gemini 2.5 Flash Lite",
        category="Text generation",
        rpm=10,
        tpm=250_000,
        rpd=20,
        supports_json_schema=True,
        supports_audio_input=True,
        deprecated=True,
        replacement_id="gemini-3.5-flash-lite",
        estimated_cost_tier="low",
        notes="Returned 404 NOT_FOUND for new users in live smoke check; remapped to gemini-3.5-flash-lite.",
    ),
    "gemma-4-31b-it": ModelSpec(
        model_id="gemma-4-31b-it",
        display_name="Gemma 4 31B",
        category="Other",
        rpm=30,
        tpm=16_000,
        rpd=14_400,
        supports_json_schema=False,  # Capability-gated JSON extraction fallback (Q3)
        estimated_cost_tier="low",
    ),
    "gemma-4-26b-a4b-it": ModelSpec(
        model_id="gemma-4-26b-a4b-it",
        display_name="Gemma 4 26B",
        category="Other",
        rpm=30,
        tpm=16_000,
        rpd=14_400,
        supports_json_schema=False,  # Capability-gated JSON extraction fallback (Q3)
        estimated_cost_tier="low",
    ),
    # --- Legacy entries retained for backward compatibility ---
    "gemini-3.5-flash": ModelSpec(
        model_id="gemini-3.5-flash",
        display_name="Gemini 3.5 Flash",
        category="Text generation",
        rpm=15,
        tpm=1_000_000,
        rpd=1_500,
        supports_json_schema=True,
        supports_audio_input=True,
        deprecated=True,
        replacement_id="gemini-3.8-flash",
    ),
    "gemini-2.5-flash": ModelSpec(
        model_id="gemini-2.5-flash",
        display_name="Gemini 2.5 Flash",
        category="Text generation",
        rpm=15,
        tpm=1_000_000,
        rpd=1_500,
        supports_json_schema=True,
        supports_audio_input=True,
        deprecated=True,
        replacement_id="gemini-3.5-flash-lite",
    ),
    # --- Batch TTS (dedicated text recitation) ---
    "gemini-3.8-flash-tts": ModelSpec(
        model_id="gemini-3.8-flash-tts",
        display_name="Gemini 3.8 Flash TTS",
        category="Multimodal",
        rpm=3,
        tpm=10_000,
        rpd=10,
        supports_audio_output=True,
        supports_speech_config=True,
        estimated_cost_tier="standard",
    ),
    "gemini-3.8-flash-lite-tts": ModelSpec(
        model_id="gemini-3.8-flash-lite-tts",
        display_name="Gemini 3.8 Flash Lite TTS",
        category="Multimodal",
        rpm=3,
        tpm=10_000,
        rpd=10,
        supports_audio_output=True,
        supports_speech_config=True,
        estimated_cost_tier="low",
    ),
    "gemini-3.1-flash-tts-preview": ModelSpec(
        model_id="gemini-3.1-flash-tts-preview",
        display_name="Gemini 3.1 Flash TTS",
        category="Multimodal",
        rpm=3,
        tpm=10_000,
        rpd=10,
        supports_audio_output=True,
        supports_speech_config=True,
        estimated_cost_tier="standard",
        notes="Preview model; verify deprecation status in Phase 0.",
    ),
    "gemini-2.5-flash-preview-tts": ModelSpec(
        model_id="gemini-2.5-flash-preview-tts",
        display_name="Gemini 2.5 Flash TTS",
        category="Multimodal",
        rpm=3,
        tpm=10_000,
        rpd=10,
        supports_audio_output=True,
        supports_speech_config=True,
        estimated_cost_tier="low",
        notes="Preview model; verify deprecation status in Phase 0.",
    ),
    # --- Live TTS (conversational audio streaming) ---
    "gemini-4-live": ModelSpec(
        model_id="gemini-4-live",
        display_name="Gemini 4 Live",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=65_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
        notes="Conversational model; check verbatim fidelity in Phase 0.",
    ),
    "gemini-3.8-live": ModelSpec(
        model_id="gemini-3.8-live",
        display_name="Gemini 3.8 Live",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=65_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
    ),
    "gemini-3.8-live-extended-thinking": ModelSpec(
        model_id="gemini-3.8-live-extended-thinking",
        display_name="Gemini 3.8 Live Extended Thinking",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=65_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
    ),
    "gemini-2.5-flash-native-audio-latest": ModelSpec(
        model_id="gemini-2.5-flash-native-audio-latest",
        display_name="Gemini 2.5 Flash Native Audio Dialog",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=1_000_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
    ),
    "gemini-3.1-flash-live-preview": ModelSpec(
        model_id="gemini-3.1-flash-live-preview",
        display_name="Gemini 3 Flash Live",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=65_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
    ),
    # --- Live Translate (end-to-end audio -> audio) ---
    "gemini-4-live-translate": ModelSpec(
        model_id="gemini-4-live-translate",
        display_name="Gemini 4 Live Translate",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=20_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
        notes="16kHz mono s16 PCM in -> 24kHz mono s16 PCM out.",
    ),
    "gemini-3.5-live-translate-preview": ModelSpec(
        model_id="gemini-3.5-live-translate-preview",
        display_name="Gemini 3.5 Live Translate",
        category="Live API",
        api_surface="developer_api",
        rpm=0,
        tpm=20_000,
        rpd=UNLIMITED_RPD_SENTINEL,
        rpm_unlimited=True,
        rpd_unlimited=True,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
        estimated_cost_tier="live_streaming",
    ),
    # --- Other Live & Supporting Models ---
    "gemini-live-1": ModelSpec(
        model_id="gemini-live-1",
        display_name="Gemini Live 1",
        category="Live API",
        rpm=5,
        tpm=65_000,
        rpd=20,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
    ),
    "gemini-live-duplex-1": ModelSpec(
        model_id="gemini-live-duplex-1",
        display_name="Gemini Live Duplex 1",
        category="Live API",
        rpm=5,
        tpm=65_000,
        rpd=5,
        supports_audio_input=True,
        supports_audio_output=True,
        supports_live_streaming=True,
        supports_speech_config=True,
    ),
    "gemini-decision-2": ModelSpec(
        model_id="gemini-decision-2",
        display_name="Gemini Decision 2",
        category="Decisions API",
        rpm=200,
        tpm=50_000,
        rpd=10_000,
    ),
    "gemini-decision-1": ModelSpec(
        model_id="gemini-decision-1",
        display_name="Gemini Decision 1",
        category="Decisions API",
        rpm=200,
        tpm=50_000,
        rpd=10_000,
    ),
    "gemini-embedding-2": ModelSpec(
        model_id="gemini-embedding-2",
        display_name="Gemini Embedding 2",
        category="Other",
        rpm=100,
        tpm=30_000,
        rpd=1_000,
    ),
    "gemini-embedding-001": ModelSpec(
        model_id="gemini-embedding-001",
        display_name="Gemini Embedding 1",
        category="Other",
        rpm=100,
        tpm=30_000,
        rpd=1_000,
    ),
}


def get_model_spec(model_id: str) -> ModelSpec | None:
    """Return the ModelSpec for a model ID, or None if unknown."""
    return MODEL_SPECS.get(model_id)


def resolve_model_id(model_id: str) -> str:
    """Remap retired/deprecated model IDs to their active replacement."""
    key = (model_id or "").strip()
    if not key:
        return key
    spec = MODEL_SPECS.get(key)
    if spec is not None and spec.deprecated and spec.replacement_id:
        return spec.replacement_id
    return DEPRECATED_MODEL_REMAP.get(key, key)


def supports_capability(model_id: str, capability: str) -> bool:
    """Check whether a catalogued model explicitly declares ``capability``."""
    spec = MODEL_SPECS.get(model_id)
    if spec is None:
        return False
    return bool(getattr(spec, capability, False))


def is_tts_only_model(model_id: str) -> bool:
    """True when ``model_id`` is a dedicated TTS audio model."""
    spec = MODEL_SPECS.get(model_id)
    return bool(spec and spec.is_tts_only)


def filter_chain_by_api_surface(
    chain: tuple[str, ...] | list[str],
    api_surface: str = DEFAULT_API_SURFACE,
) -> tuple[str, ...]:
    """Keep only models compatible with the configured API surface."""
    target = (api_surface or DEFAULT_API_SURFACE).strip().lower()
    out: list[str] = []
    for mid in chain:
        spec = MODEL_SPECS.get(mid)
        if spec is None or spec.api_surface == target:
            out.append(mid)
    return tuple(out)


def default_models_for_mode(mode: str) -> dict[str, str]:
    """Return the default model dictionary for a given pipeline mode."""
    normalized = (mode or "regular").strip().lower()
    if normalized == "live_translate":
        return {
            "live_translate": DEFAULT_LIVE_TRANSLATE_MODEL,
            "voice": "mirror",
        }
    if normalized == "live_segmented":
        return {
            "transcribe": DEFAULT_LIVE_STT_MODEL if LIVE_STT_HAS_WORD_TIMESTAMPS else DEFAULT_BATCH_STT_MODEL,
            "translation": DEFAULT_TRANSLATION_MODEL,
            "repair": DEFAULT_REPAIR_MODEL,
            "tts": DEFAULT_LIVE_TTS_MODEL,
            "alignment": DEFAULT_BATCH_STT_MODEL,
        }
    return {
        "transcribe": DEFAULT_BATCH_STT_MODEL,
        "translation": DEFAULT_TRANSLATION_MODEL,
        "repair": DEFAULT_REPAIR_MODEL,
        "tts": DEFAULT_BATCH_TTS_MODEL,
        "alignment": DEFAULT_BATCH_STT_MODEL,
    }


def estimate_job_preflight(
    duration_seconds: float,
    pipeline_mode: str = "regular",
    *,
    tts_chunk_target_s: float = 165.0,
    live_chunk_target_s: float = 480.0,
) -> dict[str, Any]:
    """Estimate API call counts, quota pressure, and cost tier for a job.

    Note: Live API models are subject to TPM, concurrency, session duration,
    and billing limits — they are never reported as unconditionally unlimited.
    """
    dur = max(1.0, float(duration_seconds or 0.0))
    mode = (pipeline_mode or "regular").strip().lower()

    if mode == "live_translate":
        chunks = max(1, math.ceil(dur / live_chunk_target_s))
        return {
            "pipeline_mode": mode,
            "duration_seconds": dur,
            "estimated_api_calls": chunks,
            "breakdown": {
                "live_translate_chunks": chunks,
                "source_stt": 0,
                "translation": 0,
                "tts_chunks": 0,
                "alignment": 0,
            },
            "rpd_pressure": "low_rpd_live_tpm_bound",
            "cost_tier": "live_streaming",
            "warnings": [
                "Live API streaming incurs audio usage cost and is subject to TPM, concurrency, and session duration limits.",
                "Per-segment transcript editing and manual timing overrides are unavailable in live_translate mode.",
            ],
        }

    stt_calls = max(1, math.ceil(dur / 1800.0))
    translation_calls = 1
    tts_chunks = max(1, math.ceil(dur / tts_chunk_target_s))
    alignment_calls = max(1, math.ceil(dur / 1800.0))
    warnings: list[str] = []

    if mode == "live_segmented":
        if tts_chunks > 0:
            warnings.append(
                "Live API STT/TTS are subject to TPM, concurrency, and session limits; "
                "main translation shares project RPD."
            )
        if not LIVE_STT_HAS_WORD_TIMESTAMPS:
            warnings.append(
                "Live STT word timestamps are unverified; batch STT is used for accurate segmentation and alignment."
            )
        return {
            "pipeline_mode": mode,
            "duration_seconds": dur,
            "estimated_api_calls": stt_calls + translation_calls + tts_chunks + alignment_calls,
            "breakdown": {
                "source_stt": stt_calls,
                "translation": translation_calls,
                "tts_chunks": tts_chunks,
                "alignment": alignment_calls,
            },
            "rpd_pressure": "shared_translation_rpd",
            "cost_tier": "live_streaming",
            "warnings": warnings,
        }

    batch_tts_rpd = MODEL_SPECS[DEFAULT_BATCH_TTS_MODEL].rpd
    if tts_chunks > batch_tts_rpd:
        warnings.append(
            f"Estimated {tts_chunks} batch TTS chunks exceed {DEFAULT_BATCH_TTS_MODEL} reference RPD ({batch_tts_rpd})."
        )
    return {
        "pipeline_mode": "regular",
        "duration_seconds": dur,
        "estimated_api_calls": stt_calls + translation_calls + tts_chunks + alignment_calls,
        "breakdown": {
            "source_stt": stt_calls,
            "translation": translation_calls,
            "tts_chunks": tts_chunks,
            "alignment": alignment_calls,
        },
        "rpd_pressure": "high" if tts_chunks > max(1, batch_tts_rpd - 2) else "normal",
        "cost_tier": "standard",
        "warnings": warnings,
    }
