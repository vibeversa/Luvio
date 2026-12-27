"""Structured JSON prompts for Gemini 3.8 Flash (PLAN sections 9-11)."""

from __future__ import annotations

from typing import Any

from app.domain.models import DubbingSegment

PROMPT_VERSION = "tr-v1"

SYSTEM_INSTRUCTIONS = """Translate naturally for spoken Persian dubbing.
CRITICAL CONVERSATIONAL NATURALNESS RULES:
Write authentic everyday spoken Iranian Persian (محاوره‌ای طبیعی و امروزی), as a real Persian dubbing actor would actually speak on screen.
Avoid stiff written/formal verbs and literal translation calques. Follow this spoken Iranian Persian style (examples, adapt to context):
- 'انجام می‌دهیم' -> 'انجام می‌دیم' / 'داریم'
- 'اگر نتوانید' -> 'اگه نتونید'
- 'هیچ کاری نمی‌توانید انجام دهید' / 'نمی‌شود کرد' -> 'هیچ کاری از دستتون برنمیاد' / 'نمی‌شه کرد'
- 'می‌توانی' -> 'می‌شه' / 'می‌تونی'
- 'بایستی' / 'سایرین' -> 'وایسی' / 'بقیه'
- 'دستان خود را به جلو دراز کنید' -> 'دستاتونو بیارین جلو' / 'دستاتونو دراز کنین'
- 'چشمانت را ببند' -> 'چشماتو ببند'
- 'به آرامی به عقب بیفت' -> 'آروم بیفت عقب'
- 'به هیچ‌کس اعتماد نکن' -> 'به هیچ‌کی اعتماد نکن'
Do NOT use bookish written forms like 'می‌شود', 'می‌توانید', 'نمی‌توانم', 'اطرافیان خود', 'چشمانت را', or 'دستانت را'. Keep the conversational register consistent across every single segment (not overly slangy, just natural everyday Tehran/Iranian dubbing Persian).
Keep character names, pronouns, register, and key terminology consistent across all segments.
Preserve the full original meaning, humor, emotion, and intent — never omit punchlines or important facts.
CRITICAL TIMING & NATURAL PACING RULES:
Each translated segment should match the provided source time window (duration_ms) naturally — neither overflowing nor ending awkwardly early (avoid making a 4s line into 1.8s).
Spoken Persian rate is approximately 2.2 to 2.6 words per second.
Target natural, expressive spoken phrasing that fills roughly 80–100% of duration_ms comfortably.
CRITICAL PRONUNCIATION & DIACRITICS RULES (اعراب‌گذاری و حرکت‌گذاری):
Persian TTS engines can mispronounce phonetically ambiguous words or homographs (e.g. reading 'یکدست' as 'یکدِست' instead of 'یکدَست').
Add explicit Persian vowel diacritics (َ ِ ُ ّ) to any words that could be ambiguous or misread by TTS (e.g., یکدَست, پُشت, مُهِمّ, دَرصَد, سِفارِش, تَوَجُّه, مُدِل).
Preserve the essential meaning, segment IDs, and timestamps exactly.
Return ONLY valid JSON matching the requested schema: one entry per input
segment with id, start_ms, end_ms, speaker unchanged, plus target
(natural concise spoken Persian with diacritics on ambiguous words), duration_target_ms (estimated spoken duration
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
    context_instruction: str | None = None,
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
                    "duration_ms": int(s.get("duration_ms", int(s["end_ms"]) - int(s["start_ms"]))),
                    "speaker": str(s.get("speaker", s.get("speaker_id", "spk_1"))),
                    "source": str(s.get("source", s.get("source_text", ""))),
                }
            )
    rules: dict[str, Any] = {
        "preserve_segment_ids": True,
        "preserve_timestamps": True,
        "one_to_one_segments": True,
        "natural_spoken_language": True,
        "do_not_add_information": True,
        "preserve_names_and_numbers": True,
        "optimize_for_voice_delivery": True,
        "persian_diacritics_for_ambiguous_words": True,
    }
    if context_instruction and context_instruction.strip():
        rules["context_style_instruction"] = context_instruction.strip()
    return {
        "task": "create_dubbing_script",
        "source_language": source_language,
        "target_language": target_language,
        "rules": rules,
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
                    (target_duration_ms or {}).get(str(f.get("id")), f.get("duration_target_ms", 0)) or 0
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


def build_condense_payload(
    flagged: list[dict[str, Any]],
    *,
    source_language: str = "en",
    target_language: str = "fa-IR",
) -> dict[str, Any]:
    """Build repair request to condense overlong segments to fit target durations."""
    items = []
    for f in flagged:
        dur_ms = int(f.get("target_duration_ms", f.get("source_duration_ms", 2000)) or 2000)
        max_words = max(1, int((dur_ms / 1000.0) * 2.3))
        items.append(
            {
                "id": str(f.get("id")),
                "source": str(f.get("source", f.get("source_text", ""))),
                "current_target": str(f.get("target", f.get("target_text", ""))),
                "target_duration_ms": dur_ms,
                "max_words": max_words,
                "reason": f"audio is too long ({f.get('target_ms', 0)}ms); MUST fit within {dur_ms}ms (max {max_words} words)",
            }
        )
    return {
        "task": "condense_dubbing_segments",
        "source_language": source_language,
        "target_language": target_language,
        "instruction": (
            "The current Persian translations are too long and cause voice audio to overrun its time slot. "
            "Re-translate or rephrase each segment in natural, fluent spoken Persian (محاوره‌ای روان) "
            "to be CONCISE, COMPACT, and PUNCHY. "
            "STRICT REQUIREMENT: Do not exceed the specified 'max_words' limit for each segment, "
            "UNLESS dropping a word would lose negation (e.g. هیچ, هیچ‌کس, هیچ‌کی, نه, نکن, نباید) "
            "or reverse/break the core meaning — NEVER drop negation or essential meaning."
        ),
        "rules": {
            "preserve_segment_ids": True,
            "natural_spoken_language": True,
            "strictly_adhere_to_max_words": True,
            "never_drop_negation_or_core_meaning": True,
            "concise_and_punchy": True,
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
