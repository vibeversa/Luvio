"""Quota-aware planning (PLAN sections 3, 26, 40).

Never hardcode call counts. Reserve 20% of daily TTS quota for retries:
TTS daily limit 10 -> 8 planned + 2 reserve.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ModelQuota:
    model: str
    rpm: int
    tpm: int
    rpd: int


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
    """Quota table from PLAN section 3."""

    quotas: dict[str, ModelQuota] = field(
        default_factory=lambda: {
            "gemini-3.8-flash": ModelQuota("gemini-3.8-flash", rpm=5, tpm=250_000, rpd=20),
            "gemini-3.5-flash": ModelQuota("gemini-3.5-flash", rpm=15, tpm=1_000_000, rpd=1500),
            "gemini-2.5-flash": ModelQuota("gemini-2.5-flash", rpm=15, tpm=1_000_000, rpd=1500),
            "gemini-3.5-flash-lite": ModelQuota(
                "gemini-3.5-flash-lite", rpm=15, tpm=250_000, rpd=500
            ),
            "gemini-3.1-flash-lite": ModelQuota(
                "gemini-3.1-flash-lite", rpm=15, tpm=250_000, rpd=500
            ),
            "gemini-3.5-transcribe": ModelQuota(
                "gemini-3.5-transcribe", rpm=3, tpm=10_000, rpd=25
            ),
            "gemini-3.1-flash-tts-preview": ModelQuota(
                "gemini-3.1-flash-tts-preview", rpm=3, tpm=10_000, rpd=10
            ),
            "gemini-2.5-flash-preview-tts": ModelQuota(
                "gemini-2.5-flash-preview-tts", rpm=3, tpm=10_000, rpd=10
            ),
            "gemini-3.8-live": ModelQuota(
                "gemini-3.8-live", rpm=0, tpm=0, rpd=10**9
            ),
            "gemini-3.1-flash-live-preview": ModelQuota(
                "gemini-3.1-flash-live-preview", rpm=0, tpm=0, rpd=10**9
            ),
        }
    )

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


DEFAULT_TTS_MODEL = "gemini-3.1-flash-tts-preview"
FALLBACK_TTS_MODEL = "gemini-3.8-live"
TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
TRANSLATION_MODEL = "gemini-3.8-flash"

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
