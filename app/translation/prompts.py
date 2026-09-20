"""Structured JSON prompts for Gemini 3.8 Flash (PLAN sections 9-11)."""

from __future__ import annotations

from typing import Any

from app.domain.models import DubbingSegment

PROMPT_VERSION = "tr-v1"

SYSTEM_INSTRUCTIONS = """Translate naturally for spoken Persian.
The translated sentence must preserve the meaning, but should be reasonably
speakable within the provided source time window. Prefer natural spoken
Persian over literal translation. Do not omit important information merely
to shorten it. Preserve segment IDs and timestamps exactly.
Return ONLY valid JSON matching the requested schema: one entry per input
segment with id, start_ms, end_ms, speaker unchanged, plus target
(natural spoken Persian), duration_target_ms (estimated spoken duration
in ms), pronunciation (usually []), and flags (usually []). Also return
global_quality and flags summary for consistency checking."""


def segment_to_input(seg: DubbingSegment) -> dict[str, Any]:
    return {
        "id": seg.id,
        "start_ms": seg.start_ms,
        "end_ms": seg.end_ms,
        "duration_ms": seg.source_duration_ms,
        "speaker": seg.speaker_id,
        "source": seg.source_text,
    }


def build_translation_payload(
    segments: list[DubbingSegment] | list[dict[str, Any]],
    *,
    source_language: str = "en",
    target_language: str = "fa-IR",
) -> dict[str, Any]:
    """Build the single whole-script request payload (PLAN section 9)."""
    items: list[dict[str, Any]] = []
    for s in segments:
        if isinstance(s, DubbingSegment):
            items.append(segment_to_input(s))
        else:
            items.append(
                {
                    "id": str(s["id"]),
                    "start_ms": int(s["start_ms"]),
                    "end_ms": int(s["end_ms"]),
                    "duration_ms": int(
                        s.get("duration_ms", int(s["end_ms"]) - int(s["start_ms"]))
                    ),
                    "speaker": str(s.get("speaker", s.get("speaker_id", "spk_1"))),
                    "source": str(s.get("source", s.get("source_text", ""))),
                }
            )
    return {
        "task": "create_dubbing_script",
        "source_language": source_language,
        "target_language": target_language,
        "rules": {
            "preserve_segment_ids": True,
            "preserve_timestamps": True,
            "one_to_one_segments": True,
            "natural_spoken_language": True,
            "do_not_add_information": True,
            "preserve_names_and_numbers": True,
            "optimize_for_voice_delivery": True,
        },
        "segments": items,
    }


def build_repair_payload(
    flagged: list[dict[str, Any]],
    *,
    source_language: str = "en",
    target_language: str = "fa-IR",
    target_duration_ms: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Single Flash-Lite repair request for all suspicious segments (PLAN 13)."""
    items = []
    for f in flagged:
        items.append(
            {
                "id": str(f.get("id")),
                "source": str(f.get("source", f.get("source_text", ""))),
                "current_target": str(f.get("target", f.get("target_text", ""))),
                "target_duration_ms": int(
                    (target_duration_ms or {}).get(
                        str(f.get("id")), f.get("duration_target_ms", 0)
                    )
                    or 0
                ),
                "reason": f.get("flag_reason", f.get("type", "flagged")),
            }
        )
    return {
        "task": "repair_dubbing_segments",
        "source_language": source_language,
        "target_language": target_language,
        "instruction": (
            "Produce a natural spoken Persian alternative with the same meaning "
            "that can be delivered comfortably in approximately the target duration."
        ),
        "rules": {
            "preserve_segment_ids": True,
            "natural_spoken_language": True,
            "do_not_add_information": True,
        },
        "segments": items,
    }


TRANSLATION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["segments"],
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "target"],
                "properties": {
                    "id": {"type": "string"},
                    "start_ms": {"type": "integer"},
                    "end_ms": {"type": "integer"},
                    "speaker": {"type": "string"},
                    "target": {"type": "string"},
                    "duration_target_ms": {"type": "integer"},
                    "pronunciation": {"type": "array"},
                    "flags": {"type": "array"},
                },
            },
        },
        "global_quality": {
            "type": "string",
            "enum": ["good", "ok", "needs_review", "bad"],
        },
        "flags": {"type": "array"},
    },
}
