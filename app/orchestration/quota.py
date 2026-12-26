"""Quota-aware planning (PLAN sections 3, 26, 40).

Never hardcode call counts. Reserve 20% of daily TTS quota for retries:
TTS daily limit 10 -> 8 planned + 2 reserve.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from app.orchestration.model_catalog import (
    DEFAULT_BATCH_STT_MODEL,
    DEFAULT_BATCH_TTS_MODEL,
    DEFAULT_LIVE_TTS_MODEL,
    DEFAULT_TRANSLATION_MODEL,
)


@dataclass(frozen=True)
class ModelQuota:
    model: str
    rpm: int
    tpm: int
    rpd: int
    category: str = ""
    display_name: str = ""
    rpm_unlimited: bool = False
    tpm_unspecified: bool = False
    rpd_unlimited: bool = False


@dataclass(frozen=True)
class ToolGroundingLimit:
    model_or_tool: str
    tool_category: str
    daily_limit: int


# Snapshot from Google AI Studio (docs/google-ai-studio-models.md)
DEFAULT_GROUNDING_LIMITS: tuple[ToolGroundingLimit, ...] = (
    ToolGroundingLimit("Gemini Transcribe 1", "Map grounding", 0),
    ToolGroundingLimit("Gemini Robotics ER 2 Preview", "Map grounding", 0),
    ToolGroundingLimit("Gemini Helium", "Map grounding", 0),
    ToolGroundingLimit("Gemini 4 Neon", "Map grounding", 0),
    ToolGroundingLimit("Gemini 4 Hydrogen", "Map grounding", 0),
    ToolGroundingLimit("Gemini 4 Carbon", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.8 Flash", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.6 Flash", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.5 Transcribe", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.5 Flash Lite", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.1 Pro", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.1 Flash TTS", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3.1 Flash Lite", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3 Flash", "Map grounding", 0),
    ToolGroundingLimit("Gemini 3 and newer", "Search grounding", 0),
    ToolGroundingLimit("Gemini 2.5 Flash Lite", "Map grounding", 0),
    ToolGroundingLimit("Gemini 2.5", "Search grounding", 1_500),
    ToolGroundingLimit("Gemini 2 Flash", "Map grounding", 0),
    ToolGroundingLimit("Gemini 2", "Search grounding", 1_500),
    ToolGroundingLimit("Default", "Search grounding", 1_500),
    ToolGroundingLimit("Deep Research Pro Preview", "Map grounding", 0),
    ToolGroundingLimit("Computer Use Preview", "Map grounding", 0),
)


@dataclass(frozen=True)
class QuotaBudget:
    daily_limit: int
    reserved_for_retry: int

    @property
    def planned_budget(self) -> int:
        return max(0, self.daily_limit - self.reserved_for_retry)


@dataclass(frozen=True)
class DubbingExecutionPlan:
    source_stt_requests: int
    translation_requests: int
    primary_tts_chunks: int
    fallback_tts_chunks: int
    target_alignment_requests: int
    estimated_api_calls: int
    notes: tuple[str, ...] = ()


@dataclass
class ModelRegistry:
    """Quota table from PLAN section 3 and docs/google-ai-studio-models.md."""

    quotas: dict[str, ModelQuota] = field(
        default_factory=lambda: {
            # --- Transcription (batch & live) ---
            "gemini-transcribe-1": ModelQuota(
                "gemini-transcribe-1",
                rpm=30,
                tpm=100_000,
                rpd=300,
                category="Live API",
                display_name="Gemini Transcribe 1",
            ),
            "gemini-3.5-transcribe": ModelQuota(
                "gemini-3.5-transcribe",
                rpm=3,
                tpm=10_000,
                rpd=25,
                category="Live API",
                display_name="Gemini 3.5 Transcribe",
            ),
            "gemini-transcribe-live-1": ModelQuota(
                "gemini-transcribe-live-1",
                rpm=0,
                tpm=50_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini Transcribe Live 1",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-3.5-transcribe-live": ModelQuota(
                "gemini-3.5-transcribe-live",
                rpm=0,
                tpm=20_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 3.5 Transcribe Live",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            # --- Translation / repair / classification ---
            "gemini-3.8-flash": ModelQuota(
                "gemini-3.8-flash",
                rpm=5,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini 3.8 Flash",
            ),
            "gemini-3.6-flash": ModelQuota(
                "gemini-3.6-flash",
                rpm=5,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini 3.6 Flash",
            ),
            "gemini-3-flash-preview": ModelQuota(
                "gemini-3-flash-preview",
                rpm=5,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini 3 Flash",
            ),
            "gemini-4-hydrogen": ModelQuota(
                "gemini-4-hydrogen",
                rpm=5,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini 4 Hydrogen",
            ),
            "gemini-helium": ModelQuota(
                "gemini-helium",
                rpm=5,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini Helium",
            ),
            # Legacy/fallback entries retained because app/config.py and providers still reference them.
            "gemini-3.5-flash": ModelQuota("gemini-3.5-flash", rpm=15, tpm=1_000_000, rpd=1500),
            "gemini-2.5-flash": ModelQuota("gemini-2.5-flash", rpm=15, tpm=1_000_000, rpd=1500),
            "gemini-3.5-flash-lite": ModelQuota(
                "gemini-3.5-flash-lite",
                rpm=15,
                tpm=250_000,
                rpd=500,
                category="Text generation",
                display_name="Gemini 3.5 Flash Lite",
            ),
            "gemini-3.1-flash-lite": ModelQuota(
                "gemini-3.1-flash-lite",
                rpm=15,
                tpm=250_000,
                rpd=500,
                category="Text generation",
                display_name="Gemini 3.1 Flash Lite",
            ),
            "gemini-2.5-flash-lite": ModelQuota(
                "gemini-2.5-flash-lite",
                rpm=10,
                tpm=250_000,
                rpd=20,
                category="Text generation",
                display_name="Gemini 2.5 Flash Lite",
            ),
            "gemma-4-31b-it": ModelQuota(
                "gemma-4-31b-it",
                rpm=30,
                tpm=16_000,
                rpd=14_400,
                category="Other",
                display_name="Gemma 4 31B",
            ),
            "gemma-4-26b-a4b-it": ModelQuota(
                "gemma-4-26b-a4b-it",
                rpm=30,
                tpm=16_000,
                rpd=14_400,
                category="Other",
                display_name="Gemma 4 26B",
            ),
            # --- Batch TTS ---
            "gemini-3.8-flash-tts": ModelQuota(
                "gemini-3.8-flash-tts",
                rpm=3,
                tpm=10_000,
                rpd=10,
                category="Multimodal",
                display_name="Gemini 3.8 Flash TTS",
            ),
            "gemini-3.8-flash-lite-tts": ModelQuota(
                "gemini-3.8-flash-lite-tts",
                rpm=3,
                tpm=10_000,
                rpd=10,
                category="Multimodal",
                display_name="Gemini 3.8 Flash Lite TTS",
            ),
            "gemini-3.1-flash-tts-preview": ModelQuota(
                "gemini-3.1-flash-tts-preview",
                rpm=3,
                tpm=10_000,
                rpd=10,
                category="Multimodal",
                display_name="Gemini 3.1 Flash TTS",
            ),
            "gemini-2.5-flash-preview-tts": ModelQuota(
                "gemini-2.5-flash-preview-tts",
                rpm=3,
                tpm=10_000,
                rpd=10,
                category="Multimodal",
                display_name="Gemini 2.5 Flash TTS",
            ),
            # --- Live dubbing & live voice ---
            "gemini-4-live-translate": ModelQuota(
                "gemini-4-live-translate",
                rpm=0,
                tpm=20_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 4 Live Translate",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-3.5-live-translate-preview": ModelQuota(
                "gemini-3.5-live-translate-preview",
                rpm=0,
                tpm=20_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 3.5 Live Translate",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-4-live": ModelQuota(
                "gemini-4-live",
                rpm=0,
                tpm=65_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 4 Live",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-3.8-live-extended-thinking": ModelQuota(
                "gemini-3.8-live-extended-thinking",
                rpm=0,
                tpm=65_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 3.8 Live Extended Thinking",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-3.8-live": ModelQuota(
                "gemini-3.8-live",
                rpm=0,
                tpm=65_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 3.8 Live",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-3.1-flash-live-preview": ModelQuota(
                "gemini-3.1-flash-live-preview",
                rpm=0,
                tpm=65_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 3 Flash Live",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-2.5-flash-native-audio-latest": ModelQuota(
                "gemini-2.5-flash-native-audio-latest",
                rpm=0,
                tpm=1_000_000,
                rpd=10**9,
                category="Live API",
                display_name="Gemini 2.5 Flash Native Audio Dialog",
                rpm_unlimited=True,
                rpd_unlimited=True,
            ),
            "gemini-live-1": ModelQuota(
                "gemini-live-1",
                rpm=5,
                tpm=65_000,
                rpd=20,
                category="Live API",
                display_name="Gemini Live 1",
            ),
            "gemini-live-duplex-1": ModelQuota(
                "gemini-live-duplex-1",
                rpm=5,
                tpm=65_000,
                rpd=5,
                category="Live API",
                display_name="Gemini Live Duplex 1",
            ),
            # --- Supporting (classification / glossary embeddings) ---
            "gemini-decision-2": ModelQuota(
                "gemini-decision-2",
                rpm=200,
                tpm=50_000,
                rpd=10_000,
                category="Decisions API",
                display_name="Gemini Decision 2",
            ),
            "gemini-decision-1": ModelQuota(
                "gemini-decision-1",
                rpm=200,
                tpm=50_000,
                rpd=10_000,
                category="Decisions API",
                display_name="Gemini Decision 1",
            ),
            "gemini-embedding-2": ModelQuota(
                "gemini-embedding-2",
                rpm=100,
                tpm=30_000,
                rpd=1_000,
                category="Other",
                display_name="Gemini Embedding 2",
            ),
            "gemini-embedding-001": ModelQuota(
                "gemini-embedding-001",
                rpm=100,
                tpm=30_000,
                rpd=1_000,
                category="Other",
                display_name="Gemini Embedding 1",
            ),
        }
    )
    grounding_limits: tuple[ToolGroundingLimit, ...] = DEFAULT_GROUNDING_LIMITS

    def plan(self, requests: int, remaining: int = 10) -> DubbingExecutionPlan:
        # Fail fast if planned exceeds available (after reserve)
        available = max(0, remaining - 2)  # 20% reserve
        if requests > available:
            raise Exception(f"quota exceeded: need {requests}, available {available}")
        return DubbingExecutionPlan(
            source_stt_requests=1,
            translation_requests=1,
            primary_tts_chunks=requests,
            fallback_tts_chunks=0,
            target_alignment_requests=1,
            estimated_api_calls=requests + 3,
        )

    def quota_for(self, model: str) -> ModelQuota:
        try:
            return self.quotas[model]
        except KeyError:
            raise KeyError(f"unknown model {model!r}") from None


DEFAULT_TTS_MODEL = DEFAULT_BATCH_TTS_MODEL
FALLBACK_TTS_MODEL = DEFAULT_LIVE_TTS_MODEL
TRANSCRIBE_MODEL = DEFAULT_BATCH_STT_MODEL
TRANSLATION_MODEL = DEFAULT_TRANSLATION_MODEL

TTS_CHUNK_TARGET_S = 165.0  # midpoint of 150-180s (PLAN section 15)
STT_MAX_S = 1800.0  # 30 min per STT request (PLAN section 2)
RETRY_RESERVE_FRACTION = 0.20


def tts_budget(daily_limit: int) -> QuotaBudget:
    """Reserve 20% of the daily TTS quota for retries."""
    reserved = max(1, math.ceil(daily_limit * RETRY_RESERVE_FRACTION))
    return QuotaBudget(daily_limit=daily_limit, reserved_for_retry=reserved)


class QuotaPlanner:
    """Decide request counts before any API call (PLAN section 40)."""

    def __init__(self, models: ModelRegistry | None = None) -> None:
        self.models = models or ModelRegistry()

    def plan(
        self,
        duration_seconds: float,
        models: ModelRegistry | None = None,
        *,
        remaining: dict[str, int] | None = None,
        tts_chunk_target_s: float = TTS_CHUNK_TARGET_S,
    ) -> DubbingExecutionPlan:
        registry = models or self.models
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive")

        tts_quota = registry.quota_for(DEFAULT_TTS_MODEL)
        budget = tts_budget(tts_quota.rpd)
        if remaining and DEFAULT_TTS_MODEL in remaining:
            avail = max(0, remaining[DEFAULT_TTS_MODEL])
            planned_allowance = max(0, avail - budget.reserved_for_retry)
        else:
            planned_allowance = budget.planned_budget

        source_stt = max(1, math.ceil(duration_seconds / STT_MAX_S))
        translation = 1  # whole-script; split only per sections 41-42
        needed_tts = max(1, math.ceil(duration_seconds / tts_chunk_target_s))
        primary = min(needed_tts, planned_allowance)
        fallback = needed_tts - primary
        alignment = max(1, math.ceil(duration_seconds / STT_MAX_S))

        notes: list[str] = []
        if fallback:
            notes.append(
                f"TTS overflow: {fallback} chunk(s) route to {FALLBACK_TTS_MODEL} "
                f"(primary budget {planned_allowance}, needed {needed_tts})"
            )
        return DubbingExecutionPlan(
            source_stt_requests=source_stt,
            translation_requests=translation,
            primary_tts_chunks=primary,
            fallback_tts_chunks=fallback,
            target_alignment_requests=alignment,
            estimated_api_calls=source_stt + translation + needed_tts + alignment,
            notes=tuple(notes),
        )
