"""Second STT pass on generated audio (PLAN sections 18-19).

The concatenated TTS chunks go through ONE gemini-3.5-transcribe request
(<=30 min), exactly like source STT. This module reuses the source STT
provider instead of duplicating SDK code; the matcher then recovers
per-segment timings locally.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from app.domain.models import WordTimestamp
from app.orchestration.model_catalog import DEFAULT_BATCH_STT_MODEL
from app.transcription.service import load_transcript, save_transcript

MODEL_ID = DEFAULT_BATCH_STT_MODEL


class TargetSTTProvider(Protocol):
    async def transcribe(self, audio_path: Path, *, language: str | None = None) -> list[WordTimestamp]: ...


async def transcribe_target_audio(
    audio_path: Path,
    *,
    language: str,
    provider: TargetSTTProvider,
) -> list[WordTimestamp]:
    """One STT request for the whole generated-audio artifact."""
    return await provider.transcribe(audio_path, language=language)


def save_target_transcript(words: list[WordTimestamp], path: Path) -> Path:
    return save_transcript(words, path)


def load_target_transcript(path: Path) -> list[WordTimestamp]:
    return load_transcript(path)
