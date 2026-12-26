"""Whole-script translation service (PLAN Stage 4).

Normal path is exactly 1 translation request for the entire script.
Repair via Flash-Lite fires at most 1 extra batch, and only when the
primary output flags segments medium+. Never per-segment calls.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Protocol

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.orchestration.model_catalog import (
    DEFAULT_REPAIR_MODEL,
    DEFAULT_TRANSLATION_MODEL,
)
from app.orchestration.planner import plan_translation
from app.translation.diacritics import apply_persian_diacritics
from app.translation.prompts import (
    PROMPT_VERSION,
    build_repair_payload,
    build_translation_payload,
)
from app.translation.validators import collect_repair_ids, validate_translation_output

logger = logging.getLogger("app.translation.service")

MODEL_ID = DEFAULT_TRANSLATION_MODEL
REPAIR_MODEL_ID = DEFAULT_REPAIR_MODEL

# Overlap context when a (rare) split is unavoidable (PLAN section 42).
SPLIT_OVERLAP = 2


class PrimaryTranslator(Protocol):
    requests_made: int

    async def repair_timing(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Single-batch Flash-Lite rewrite for flagged timing segments
        if not hasattr(self, "_repair_translator") or self._repair_translator is None:
            from app.translation.providers.gemini_flash_lite import GeminiFlashLiteRepair

            self._repair_translator = GeminiFlashLiteRepair(self.api_key or "")
        return await self._repair_translator.repair_payload(payload)

    async def translate_payload(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class RepairTranslator(Protocol):
    requests_made: int

    async def repair_payload(self, payload: dict[str, Any]) -> dict[str, Any]: ...


def translation_cache_key(
    source_texts: list[str],
    *,
    source_language: str,
    target_language: str,
    prompt_version: str = PROMPT_VERSION,
    model: str = MODEL_ID,
) -> str:
    """Deterministic key per PLAN section 34."""
    h = hashlib.sha256()
    for part in (
        "\n".join(source_texts),
        source_language,
        target_language,
        prompt_version,
        model,
    ):
        h.update(b"\x00")
        h.update(part.encode("utf-8"))
    return h.hexdigest()[:32]


def apply_translation(project: DubbingProject, items: list[dict[str, Any]]) -> DubbingProject:
    """Fill target_text on the project. Timeline already validated."""
    by_id = {str(i["id"]): i for i in items}
    is_persian = project.target_language.lower().startswith("fa")
    for seg in project.segments:
        item = by_id[seg.id]
        raw_target = str(item["target"]).strip()
        seg.target_text = apply_persian_diacritics(raw_target) if is_persian else raw_target
        seg.status = SegmentStatus.TRANSLATED
    return project


def save_translation(output: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_translation(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"translation file {path} must hold a JSON object")
    return data


def split_for_translation(segments: list[DubbingSegment], num_chunks: int) -> list[list[DubbingSegment]]:
    """Contiguous split with prev/next overlap context (PLAN section 42).

    Semantic chapter detection is future work; contiguity + overlap
    preserves context at boundaries without inventing a new architecture.
    """
    if num_chunks <= 1:
        return [list(segments)]
    n = len(segments)
    size = max(1, (n + num_chunks - 1) // num_chunks)
    batches: list[list[DubbingSegment]] = []
    for start in range(0, n, size):
        end = min(n, start + size)
        lo = max(0, start - SPLIT_OVERLAP)
        hi = min(n, end + SPLIT_OVERLAP)
        batches.append(segments[lo:hi])
    return batches


class TranslationService:
    """Orchestrates whole-script translation + conditional repair batch."""

    def __init__(
        self,
        primary: PrimaryTranslator,
        repair: RepairTranslator | None = None,
        *,
        prompt_version: str = PROMPT_VERSION,
    ) -> None:
        self.primary = primary
        self.repair = repair
        self.prompt_version = prompt_version
        self.primary_requests = 0
        self.repair_requests = 0

    async def translate_project(
        self,
        project: DubbingProject,
        *,
        source_language: str | None = None,
        target_language: str | None = None,
        context_instruction: str | None = None,
    ) -> DubbingProject:
        if not project.segments:
            raise ValueError("project has no segments to translate")
        src = source_language or project.source_language
        tgt = target_language or project.target_language

        total_chars = sum(len(s.source_text) for s in project.segments)
        plan = plan_translation(len(project.segments), total_chars)
        batches = split_for_translation(project.segments, plan.requests)
        if plan.split:
            logger.warning(
                "translation split into %d requests (%d/%d est. tokens)",
                len(batches),
                plan.estimated_input_tokens,
                plan.estimated_output_tokens,
            )

        merged: dict[str, dict[str, Any]] = {}
        merged_flags: list[dict[str, Any]] = []
        merged_quality = "good"
        for batch in batches:
            # Overlap segments are context only; dedupe on merge.
            payload = build_translation_payload(
                batch,
                source_language=src,
                target_language=tgt,
                context_instruction=context_instruction,
            )
            output = await self.primary.translate_payload(payload)
            self.primary_requests += 1
            items = validate_translation_output(batch, _scope(output, batch))
            for item in items:
                merged[str(item["id"])] = item
            merged_flags.extend(output.get("flags", []) or [])
            if output.get("global_quality") not in (None, "good"):
                merged_quality = str(output.get("global_quality"))

        combined: dict[str, Any] = {
            "segments": [merged[s.id] for s in project.segments],
            "global_quality": merged_quality,
            "flags": merged_flags,
        }

        repair_ids = collect_repair_ids(combined)
        if repair_ids and self.repair is not None:
            flagged = [merged[i] for i in repair_ids]
            for item in flagged:
                seg = next(s for s in project.segments if s.id == item["id"])
                item["source"] = seg.source_text
            repair_payload = build_repair_payload(flagged, source_language=src, target_language=tgt)
            repaired = await self.repair.repair_payload(repair_payload)
            self.repair_requests += 1
            repair_batch = [s for s in project.segments if s.id in set(repair_ids)]
            fixed = validate_translation_output(
                repair_batch,
                _scope(repaired, repair_batch),
            )
            for item in fixed:
                merged[str(item["id"])] = item
            combined["segments"] = [merged[s.id] for s in project.segments]
        elif repair_ids:
            logger.warning("translation flags %s but no repair provider wired", repair_ids)

        return apply_translation(project, combined["segments"])


def _scope(output: dict[str, Any], batch: list[DubbingSegment]) -> dict[str, Any]:
    """Narrow a batch response to its batch for validation.

    Overlap context means a provider may echo context segments; accept
    any superset but require all batch IDs present. Enforces timeline
    immutability from the source segments.
    """
    by_id = {s.id: s for s in batch}
    ids = set(by_id.keys())
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for i in output.get("segments", []) or []:
        if not isinstance(i, dict):
            continue
        sid = str(i.get("id"))
        if sid in ids and sid not in seen:
            seen.add(sid)
            seg = by_id[sid]
            item_copy = dict(i)
            # Enforce immutable timeline from source segment
            item_copy["start_ms"] = seg.start_ms
            item_copy["end_ms"] = seg.end_ms
            item_copy["speaker"] = seg.speaker_id
            item_copy["speaker_id"] = seg.speaker_id
            items.append(item_copy)
    missing = ids - seen
    if missing:
        raise ValueError(f"translation output missing segments {sorted(missing)}")
    return {**output, "segments": items}
