"""Director notes / audio profile injection (PLAN section 17)."""

from __future__ import annotations

from app.domain.models import DubbingSegment, VoiceProfile


def build_tts_prompt(segments: list[DubbingSegment], voice: VoiceProfile) -> str:
    lines = [
        f"AUDIO PROFILE:\n{voice.audio_profile}",
        f"SCENE:\n{voice.scene}",
        f"DIRECTOR NOTES:\n{voice.director_notes}",
        "IMPORTANT: Speak the supplied utterances exactly. Do not read segment "
        "IDs, timestamps, or metadata. Maintain the order. Leave natural short "
        "pauses between utterances.",
        "UTTERANCES:",
    ]
    for i, seg in enumerate(segments, 1):
        lines.append(f"[{i}] ({seg.id})\n{seg.target_text or ''}")
    return "\n\n".join(lines)
