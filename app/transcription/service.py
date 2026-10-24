"""Source transcription service: 1 STT request -> segment IR."""

from __future__ import annotations

import json
from pathlib import Path

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingSegment, WordTimestamp
from app.transcription.segmentation import build_segments


def save_transcript(words: list[WordTimestamp], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"words": [w.to_dict() for w in words]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def load_transcript(path: Path) -> list[WordTimestamp]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["words"] if isinstance(data, dict) else data
    return [WordTimestamp.from_dict(w) for w in items]


def words_to_segments(words: list[WordTimestamp]) -> list[DubbingSegment]:
    segs = build_segments(words)
    for s in segs:
        s.status = SegmentStatus.TRANSCRIBED
    return segs


def save_segments(segments: list[DubbingSegment], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"segments": [s.to_dict() for s in segments]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return path
