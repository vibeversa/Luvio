"""Segment-aware intermediate representation (IR) for dubbing jobs.

This is the architectural hinge between the legacy fast path (one long
translated stream + one global ``atempo``) and a quality offline path
(segment -> translate -> TTS -> per-segment timing -> mix -> render).

Design notes:
- Pure stdlib, JSON-serializable, no provider SDK imports here.
- ``DubbingProject`` is the durable unit saved in the job manifest.
- A segment with ``status="done"`` must have validated artifacts on disk;
  never mark complete on provider success alone (see manifest.py).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PIPELINE_VERSION = "segment-v1"

VALID_STATUSES = {
    "pending",
    "transcribed",
    "translated",
    "synthesized",
    "timed",
    "done",
    "failed",
}


@dataclass
class DubbingSegment:
    id: str
    source_start: float
    source_end: float
    speaker_id: str | None = None
    source_text: str = ""
    translated_text: str | None = None
    target_duration: float | None = None
    generated_duration: float | None = None
    audio_path: str | None = None
    status: str = "pending"

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("segment id is required")
        if self.source_end <= self.source_start:
            raise ValueError(f"segment {self.id}: end must be > start")
        if self.source_start < 0:
            raise ValueError(f"segment {self.id}: start must be >= 0")
        if self.status not in VALID_STATUSES:
            raise ValueError(f"segment {self.id}: unknown status {self.status!r}")

    @property
    def source_duration(self) -> float:
        return self.source_end - self.source_start

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> DubbingSegment:
        return DubbingSegment(
            id=str(data["id"]),
            source_start=float(data["source_start"]),
            source_end=float(data["source_end"]),
            speaker_id=data.get("speaker_id"),
            source_text=str(data.get("source_text", "")),
            translated_text=data.get("translated_text"),
            target_duration=None if data.get("target_duration") is None else float(data["target_duration"]),
            generated_duration=None if data.get("generated_duration") is None else float(data["generated_duration"]),
            audio_path=data.get("audio_path"),
            status=str(data.get("status", "pending")),
        )


@dataclass
class DubbingProject:
    project_id: str
    source_media: str
    source_language: str = "en"
    target_language: str = "fa"
    segments: list[DubbingSegment] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    pipeline_version: str = PIPELINE_VERSION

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
        for spk_segs in by_speaker.values():
            ordered = sorted(spk_segs, key=lambda s: s.source_start)
            for a, b in zip(ordered, ordered[1:]):
                if b.source_start < a.source_end - 1e-6:
                    raise ValueError(f"overlapping segments: {a.id} and {b.id}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "source_media": self.source_media,
            "source_language": self.source_language,
            "target_language": self.target_language,
            "pipeline_version": self.pipeline_version,
            "artifacts": dict(self.artifacts),
            "segments": [s.to_dict() for s in self.segments],
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> DubbingProject:
        return DubbingProject(
            project_id=str(data["project_id"]),
            source_media=str(data.get("source_media", "")),
            source_language=str(data.get("source_language", "en")),
            target_language=str(data.get("target_language", "fa")),
            segments=[DubbingSegment.from_dict(s) for s in data.get("segments", [])],
            artifacts=dict(data.get("artifacts", {})),
            pipeline_version=str(data.get("pipeline_version", PIPELINE_VERSION)),
        )

    def total_source_duration(self) -> float:
        if not self.segments:
            return 0.0
        return max(s.source_end for s in self.segments)


def load_segments_json(path: Path) -> list[DubbingSegment]:
    """Load segments from ``{"segments": [...]}`` or a bare list."""
    import json

    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    items = data["segments"] if isinstance(data, dict) else data
    return [DubbingSegment.from_dict(s) for s in items]


def save_segments_json(segments: list[DubbingSegment], path: Path) -> None:
    import json

    Path(path).write_text(
        json.dumps({"segments": [s.to_dict() for s in segments]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
