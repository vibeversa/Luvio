"""Quota-aware TTS orchestration (PLAN sections 14-16, 26-28, 40, 54).

Routing (PLAN section 28):

                      TTS REQUEST
                           │
                           ▼
                 Daily TTS budget?
                    /          \\
                  YES           NO
                   │             │
                   ▼             ▼
          Gemini 3.1 TTS   Gemini 3.8 Live
                   │             │
                   └──────┬──────┘
                          ▼
                    Target Audio

Strategies:
  quality    -> primary only; raises QuotaExceededError instead of
                silently degrading voice consistency when over budget.
  balanced   -> primary until budget, Live overflow for the rest.
  throughput -> Live only; gated behind live_benchmark_passed (PLAN 54).

Chunk-level requests only. Cache key per PLAN section 34 covers the
translated chunk + speaker profile + prompt version + model, so a
retranslation invalidates exactly its chunks. Files are tts/chunk-XXX.wav
with a .key sidecar carrying the cache key.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment, VoiceProfile
from app.errors import ConfigurationError, OutputError, QuotaExceededError
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_TTS_MODEL,
    DEFAULT_LIVE_TTS_MODEL,
)
from app.orchestration.quota import QuotaPlanner
from app.tts.chunking import TTSChunk, plan_chunks, speaker_voice_map_for_project

logger = logging.getLogger("app.tts.service")

SPEAKER_VOICE_MAP = {
    "spk_1": "voice_a",
    "spk_2": "voice_b",
    "spk_3": "voice_c",
}

MODEL_ID = DEFAULT_BATCH_TTS_MODEL
OVERFLOW_MODEL_ID = DEFAULT_LIVE_TTS_MODEL

TTS_PROMPT_VERSION = "tts-v1"
TTS_STRATEGIES = ("quality", "balanced", "throughput")


class ChunkSynthesizer(Protocol):
    model: str
    requests_made: int

    async def synthesize_chunk(
        self,
        segments: list[DubbingSegment],
        voice: VoiceProfile,
        out_path: Path,
    ) -> Path: ...


@dataclass(frozen=True)
class TTSRun:
    chunks: list[TTSChunk]
    paths: list[Path]


def tts_cache_key(
    chunk_targets: list[str],
    voice: VoiceProfile,
    *,
    prompt_version: str = TTS_PROMPT_VERSION,
    model: str = MODEL_ID,
) -> str:
    """Deterministic key per PLAN section 34."""
    h = hashlib.sha256()
    for part in (
        "\n".join(chunk_targets),
        voice.id,
        voice.voice_name,
        voice.audio_profile,
        voice.scene,
        voice.director_notes,
        prompt_version,
        model,
    ):
        h.update(b"\x00")
        h.update(part.encode("utf-8"))
    return h.hexdigest()[:32]


def chunk_filename(chunk_id: str) -> str:
    return f"{chunk_id}.wav"


def _read_key(sidecar: Path) -> str | None:
    try:
        return sidecar.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


class TTSService:
    """Routes chunk synthesis across primary/overflow within quota."""

    def __init__(
        self,
        primary: ChunkSynthesizer,
        overflow: ChunkSynthesizer | None = None,
        *,
        strategy: str = "balanced",
        quota: QuotaPlanner | None = None,
        live_benchmark_passed: bool = False,
        force_live_tts: bool = False,
    ) -> None:
        if strategy not in TTS_STRATEGIES:
            raise ConfigurationError(f"unknown TTS strategy {strategy!r}")
        self.primary = primary
        self.overflow = overflow
        self.strategy = strategy
        self.quota = quota or QuotaPlanner()
        self.live_benchmark_passed = live_benchmark_passed
        self.force_live_tts = force_live_tts
        self.primary_requests = 0
        self.overflow_requests = 0

    def _route(self, num_chunks: int, duration_s: float, remaining: dict[str, int] | None) -> list[str]:
        """Provider slot per chunk: 'primary' or 'overflow'."""
        if self.force_live_tts:
            if self.overflow is None:
                raise ConfigurationError("live_segmented mode (force_live_tts) needs a Live TTS provider")
            logger.info(
                "Routing %d chunk(s) directly to Live TTS (force_live_tts=True; live_benchmark_passed=%s)",
                num_chunks,
                self.live_benchmark_passed,
            )
            return ["overflow"] * num_chunks
        if self.strategy == "throughput":
            if self.overflow is None:
                raise ConfigurationError("throughput strategy needs an overflow provider")
            if not self.live_benchmark_passed:
                raise ConfigurationError(
                    "throughput strategy requires a passed Live-vs-3.1 benchmark (PLAN section 54)"
                )
            return ["overflow"] * num_chunks
        plan = self.quota.plan(duration_s, remaining=remaining)
        if self.strategy == "quality":
            if plan.fallback_tts_chunks > 0:
                raise QuotaExceededError(
                    f"quality strategy needs {num_chunks} primary TTS calls but "
                    f"only {plan.primary_tts_chunks} fit the reserved budget; "
                    f"use balanced strategy or wait for quota reset"
                )
            return ["primary"] * num_chunks
        # balanced
        slots = ["primary"] * plan.primary_tts_chunks + ["overflow"] * plan.fallback_tts_chunks
        if len(slots) < num_chunks:
            # Planner estimated fewer chunks than the chunker produced
            # (durations are advisory until real TTS timings arrive).
            slots += ["overflow"] * (num_chunks - len(slots))
        slots = slots[:num_chunks]
        if "overflow" in slots and self.overflow is None:
            raise ConfigurationError(
                "balanced strategy needs an overflow provider for "
                f"{slots.count('overflow')} chunk(s) beyond primary budget"
            )
        return slots

    async def synthesize_project(
        self,
        project: DubbingProject,
        voice: VoiceProfile,
        tts_dir: Path,
        *,
        remaining: dict[str, int] | None = None,
        speaker_voices: dict[str, VoiceProfile] | None = None,
    ) -> TTSRun:
        if not project.segments:
            raise ValueError("project has no segments to synthesize")
        missing = [s.id for s in project.segments if not (s.target_text or "").strip()]
        if missing:
            raise OutputError(f"segments lack target_text for {missing} (translate first)")
        tts_dir.mkdir(parents=True, exist_ok=True)
        active_voices = speaker_voices if speaker_voices is not None else (project.speaker_voices or {})
        sv_map = (
            {spk: vp.voice_name for spk, vp in active_voices.items()}
            if len(active_voices) >= 2
            else speaker_voice_map_for_project(project)
        )
        chunks = plan_chunks(project.segments, speaker_voice_map=sv_map)
        by_id = {s.id: s for s in project.segments}
        duration_s = max(1.0, project.total_source_duration_ms() / 1000.0)
        slots = self._route(len(chunks), duration_s, remaining)

        paths: list[Path] = []
        for chunk, slot in zip(chunks, slots):
            segs = [by_id[sid] for sid in chunk.segments]
            provider = self.primary if slot == "primary" else self.overflow
            assert provider is not None
            chunk_voice = active_voices.get(segs[0].speaker_id, voice) if active_voices else voice
            key = tts_cache_key(
                [s.target_text or "" for s in segs],
                chunk_voice,
                model=provider.model,
            )
            out = tts_dir / chunk_filename(chunk.chunk_id)
            sidecar = out.with_suffix(".key")
            if out.exists() and out.stat().st_size > 44 and _read_key(sidecar) == key:
                paths.append(out)
                continue
            await provider.synthesize_chunk(segs, chunk_voice, out)
            if slot == "primary":
                self.primary_requests += 1
            else:
                self.overflow_requests += 1
            actual_model = getattr(provider, "model_used", getattr(provider, "model", None))
            sidecar_key = (
                tts_cache_key([s.target_text or "" for s in segs], chunk_voice, model=actual_model)
                if actual_model
                else key
            )
            sidecar.write_text(sidecar_key, encoding="utf-8")
            paths.append(out)
            for s in segs:
                if s.status != SegmentStatus.FAILED:
                    s.status = SegmentStatus.SYNTHESIZED
        return TTSRun(chunks=chunks, paths=paths)
