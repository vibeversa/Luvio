"""V2 domain models (PLAN sections 31, 43).

DubbingSegment / DubbingProject / VoiceProfile plus the WordTimestamp
helper that feeds the deterministic local segmenter. All models are
JSON-serializable for manifest caching (PLAN sections 32-34).

Critical constraint enforced here: translation must not change the
timeline — start_ms / end_ms / speaker are immutable once transcribed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.domain.enums import SegmentStatus
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_STT_MODEL,
    DEFAULT_BATCH_TTS_MODEL,
    DEFAULT_TRANSLATION_MODEL,
)

PIPELINE_VERSION = "dub-v2"


@dataclass
class WordTimestamp:
    """Single word from STT with timing and speaker (PLAN section 5)."""

    word: str
    start_ms: int
    end_ms: int
    speaker: str = "spk_1"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> WordTimestamp:
        return WordTimestamp(
            word=str(data["word"]),
            start_ms=int(data["start_ms"]),
            end_ms=int(data["end_ms"]),
            speaker=str(data.get("speaker", "spk_1")),
        )


@dataclass
class DubbingSegment:
    """Single dubbing unit with immutable source timeline."""

    id: str
    start_ms: int
    end_ms: int
    speaker_id: str
    source_text: str
    target_text: str | None = None
    generated_audio_path: str | None = None
    target_audio_start_ms: int | None = None
    target_audio_end_ms: int | None = None
    alignment_confidence: float | None = None
    status: SegmentStatus = SegmentStatus.PENDING

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("segment id is required")
        if self.end_ms <= self.start_ms:
            raise ValueError(f"segment {self.id}: end_ms must be > start_ms")
        if self.start_ms < 0:
            raise ValueError(f"segment {self.id}: start_ms must be >= 0")
        if isinstance(self.status, str):
            self.status = SegmentStatus(self.status)
        if self.alignment_confidence is not None and not (0.0 <= self.alignment_confidence <= 1.0):
            raise ValueError(f"segment {self.id}: alignment_confidence must be 0..1")

    @property
    def source_duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    @property
    def target_audio_duration_ms(self) -> int | None:
        if self.target_audio_start_ms is None or self.target_audio_end_ms is None:
            return None
        return self.target_audio_end_ms - self.target_audio_start_ms

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @staticmethod
    def from_dict(data: dict[str, Any]) -> DubbingSegment:
        return DubbingSegment(
            id=str(data["id"]),
            start_ms=int(data["start_ms"]),
            end_ms=int(data["end_ms"]),
            speaker_id=str(data.get("speaker_id", "spk_1")),
            source_text=str(data.get("source_text", "")),
            target_text=data.get("target_text"),
            generated_audio_path=data.get("generated_audio_path"),
            target_audio_start_ms=(
                None if data.get("target_audio_start_ms") is None else int(data["target_audio_start_ms"])
            ),
            target_audio_end_ms=(None if data.get("target_audio_end_ms") is None else int(data["target_audio_end_ms"])),
            alignment_confidence=(
                None if data.get("alignment_confidence") is None else float(data["alignment_confidence"])
            ),
            status=SegmentStatus(str(data.get("status", "pending"))),
        )


@dataclass
class VoiceProfile:
    """Reusable TTS voice for consistency across chunks (PLAN section 43)."""

    id: str
    model: str
    voice_name: str
    audio_profile: str
    scene: str
    director_notes: str
    vibe: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> VoiceProfile:
        return VoiceProfile(
            id=str(data["id"]),
            model=str(data.get("model", "")),
            voice_name=str(data.get("voice_name", "")),
            audio_profile=str(data.get("audio_profile", "")),
            scene=str(data.get("scene", "")),
            director_notes=str(data.get("director_notes", "")),
            vibe=str(data["vibe"]) if data.get("vibe") is not None else None,
        )


DEFAULT_MALE_VOICE_PROFILE = VoiceProfile(
    id="fa-male-01",
    model=DEFAULT_BATCH_TTS_MODEL,
    voice_name="Charon",
    audio_profile="Authentic Iranian Persian male speaker, 30-40, clear, warm, articulate and grounded.",
    scene="Natural spoken Persian narration and video explainer.",
    director_notes=(
        "Speak naturally as an articulate native Iranian Persian speaker. "
        "Conversational, calm, clear, confident male voice. "
        "CRITICAL: Strictly avoid exaggerated, theatrical, cartoonish, or overly dramatic intonation. "
        "Do not sound like a television advertisement, cartoon character, or news reader. "
        "Keep pitch variations smooth and grounded, with natural conversational Iranian Persian pacing. "
        "Maintain consistent speaker identity."
    ),
)

DEFAULT_FEMALE_VOICE_PROFILE = VoiceProfile(
    id="fa-female-01",
    model=DEFAULT_BATCH_TTS_MODEL,
    voice_name="Kore",
    audio_profile="Authentic Iranian Persian female speaker, 30-40, calm, soothing, articulate and grounded.",
    scene="Natural spoken Persian narration and video explainer.",
    director_notes=(
        "Speak naturally as an articulate native Iranian Persian speaker. "
        "Conversational, calm, clear, confident female voice. "
        "CRITICAL: Strictly avoid exaggerated, theatrical, cartoonish, or overly dramatic intonation. "
        "Do not sound like a television advertisement, cartoon character, or news reader. "
        "Keep pitch variations smooth and grounded, with natural conversational Iranian Persian pacing. "
        "Maintain consistent speaker identity."
    ),
)

DEFAULT_VOICE_PROFILE = DEFAULT_MALE_VOICE_PROFILE


@dataclass
class DubbingProject:
    """Central IR for a dubbing job (PLAN sections 7, 31)."""

    project_id: str
    source_media: str
    source_language: str = "en"
    target_language: str = "fa"
    segments: list[DubbingSegment] = field(default_factory=list)
    translation_model: str = DEFAULT_TRANSLATION_MODEL
    tts_model: str = DEFAULT_BATCH_TTS_MODEL
    transcribe_model: str = DEFAULT_BATCH_STT_MODEL
    pipeline_version: str = PIPELINE_VERSION
    speaker_voices: dict[str, VoiceProfile] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.project_id:
            raise ValueError("project_id is required")
        ids = [s.id for s in self.segments]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate segment ids")
        # In polyphonic dubbing, segments across different speakers may overlap.
        # Enforce non-overlapping invariant within each speaker track.
        by_speaker: dict[str, list[DubbingSegment]] = {}
        for s in self.segments:
            by_speaker.setdefault(s.speaker_id or "default", []).append(s)
        for spk, spk_segs in by_speaker.items():
            ordered = sorted(spk_segs, key=lambda s: s.start_ms)
            for a, b in zip(ordered, ordered[1:]):
                if b.start_ms < a.end_ms:
                    raise ValueError(f"overlapping segments for speaker {spk}: {a.id} and {b.id}")

    @property
    def languages(self) -> dict[str, str]:
        return {"source": self.source_language, "target": self.target_language}

    @property
    def models_used(self) -> dict[str, str]:
        return {
            "transcribe": self.transcribe_model,
            "translation": self.translation_model,
            "tts": self.tts_model,
        }

    def total_source_duration_ms(self) -> int:
        if not self.segments:
            return 0
        return max(s.end_ms for s in self.segments)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "project_id": self.project_id,
            "source_media": self.source_media,
            "source_language": self.source_language,
            "target_language": self.target_language,
            "translation_model": self.translation_model,
            "tts_model": self.tts_model,
            "transcribe_model": self.transcribe_model,
            "pipeline_version": self.pipeline_version,
            "segments": [s.to_dict() for s in self.segments],
        }
        if self.speaker_voices:
            data["speaker_voices"] = {spk: vp.to_dict() for spk, vp in self.speaker_voices.items()}
        return data

    @staticmethod
    def from_dict(data: dict[str, Any]) -> DubbingProject:
        models = data.get("models_used", {}) if isinstance(data, dict) else {}
        raw_sv = data.get("speaker_voices") or {}
        speaker_voices: dict[str, VoiceProfile] = {}
        if isinstance(raw_sv, dict):
            for spk, vp in raw_sv.items():
                if isinstance(vp, dict):
                    speaker_voices[str(spk)] = VoiceProfile.from_dict(vp)
        return DubbingProject(
            project_id=str(data["project_id"]),
            source_media=str(data.get("source_media", "")),
            source_language=str(data.get("source_language", "en")),
            target_language=str(data.get("target_language", "fa")),
            segments=[DubbingSegment.from_dict(s) for s in data.get("segments", [])],
            translation_model=str(data.get("translation_model", models.get("translation", DEFAULT_TRANSLATION_MODEL))),
            tts_model=str(data.get("tts_model", models.get("tts", DEFAULT_BATCH_TTS_MODEL))),
            transcribe_model=str(data.get("transcribe_model", models.get("transcribe", DEFAULT_BATCH_STT_MODEL))),
            pipeline_version=str(data.get("pipeline_version", PIPELINE_VERSION)),
            speaker_voices=speaker_voices,
        )


def ensure_timeline_immutable(
    before: list[DubbingSegment], after: list[dict[str, Any]], *, context: str = "translation"
) -> None:
    """Validate that an LLM output did not change the timeline.

    Raises ValueError on: segment count mismatch, missing/extra ID,
    modified start_ms / end_ms / speaker. The model may only fill
    target text and advisory duration (PLAN sections 10-11).
    """
    before_by_id = {s.id: s for s in before}
    after_ids = [str(a.get("id")) for a in after]
    if len(after) != len(before) or set(after_ids) != set(before_by_id):
        raise ValueError(
            f"{context}: segment count/id mismatch (expected {sorted(before_by_id)}, got {sorted(after_ids)})"
        )
    for item in after:
        seg_id = str(item["id"])
        seg = before_by_id[seg_id]
        for key, expected in (
            ("start_ms", seg.start_ms),
            ("end_ms", seg.end_ms),
            ("speaker", seg.speaker_id),
            ("speaker_id", seg.speaker_id),
        ):
            if key in item and item[key] not in (None, expected, str(expected)):
                # Accept both "speaker" and "speaker_id" spellings.
                if key in ("speaker", "speaker_id") and str(item[key]) == seg.speaker_id:
                    continue
                if int(item[key]) == expected:
                    continue
                raise ValueError(
                    f"{context}: segment {seg_id}: immutable field {key} modified "
                    f"(expected {expected}, got {item[key]})"
                )
        if "start_ms" in item and int(item["start_ms"]) != seg.start_ms:
            raise ValueError(f"{context}: segment {seg_id}: start_ms modified")
        if "end_ms" in item and int(item["end_ms"]) != seg.end_ms:
            raise ValueError(f"{context}: segment {seg_id}: end_ms modified")


def project_artifact_path(job_dir: Path, name: str = "project.json") -> Path:
    return Path(job_dir) / name
