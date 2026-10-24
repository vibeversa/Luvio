"""Provider contracts (interfaces) for V2 (PLAN sections 2, 5, 8, 14, 18).

All batch-level: API requests map to stages, not segments (PLAN section 1).
Per-segment API calls are forbidden except a retry of a failed chunk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from app.domain.models import DubbingProject, DubbingSegment, VoiceProfile, WordTimestamp


class SourceTranscriber(Protocol):
    """One STT request per source file (<=30 min)."""

    async def transcribe(self, audio_path: Path, *, language: str | None = None) -> list[WordTimestamp]: ...


class ScriptTranslator(Protocol):
    """One translation request per whole script."""

    async def translate_project(self, project: DubbingProject) -> DubbingProject: ...


class RepairTranslator(Protocol):
    """Flash-Lite exception path: one repair request for all flagged segments."""

    async def repair(self, segments: list[DubbingSegment], *, context: str = "") -> list[DubbingSegment]: ...


class TTSChunkSynthesizer(Protocol):
    """Chunk-level TTS: one request per 150-180s chunk, never per segment."""

    async def synthesize_chunk(
        self,
        segments: list[DubbingSegment],
        voice: VoiceProfile,
        out_path: Path,
    ) -> Path: ...


class TargetTranscriber(Protocol):
    """Second STT pass on generated audio (one request per <=30 min)."""

    async def transcribe_generated(self, audio_path: Path, *, language: str) -> list[WordTimestamp]: ...


class MediaProber(Protocol):
    def probe(self, path: Path): ...


class AudioExtractor(Protocol):
    def extract(self, input_path: Path, out_path: Path) -> Path: ...
