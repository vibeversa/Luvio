"""Director notes / audio profile injection (PLAN section 17)."""

from __future__ import annotations

from app.domain.models import DubbingSegment, VoiceProfile
from app.translation.diacritics import apply_persian_diacritics


def build_tts_prompt(segments: list[DubbingSegment], voice: VoiceProfile) -> str:
    lines = [
        f"AUDIO PROFILE:\n{voice.audio_profile}",
        f"SCENE:\n{voice.scene}",
        f"DIRECTOR NOTES:\n{voice.director_notes}\n"
        "PRONUNCIATION: Strictly respect all vocalization and diacritical marks (َ ِ ُ ّ) in Persian utterances.",
        "IMPORTANT: Speak the supplied utterances exactly. Do not read segment "
        "IDs, timestamps, or metadata. Maintain the order. Leave natural short "
        "pauses between utterances.",
        "UTTERANCES:",
    ]
    for i, seg in enumerate(segments, 1):
        utterance_text = apply_persian_diacritics(seg.target_text or "")
        lines.append(f"[{i}] ({seg.id})\n{utterance_text}")
    return "\n\n".join(lines)
