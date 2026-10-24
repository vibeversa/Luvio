"""Segment timing planner (PLAN sections 22-24).

Per segment: source window vs real TTS duration (from alignment) gives a
local decision — never a global stretch:

  <=5%   accept (place + pad)
  5-10%  gentle local atempo
  10-20% translation rewrite candidate (Flash-Lite exception batch)
  >20%   regenerate (chunk-level TTS retry)

Thresholds are module constants so they stay tunable (PLAN section 23).
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject
from app.util.process_manager import SubprocessManager

ACCEPT = 0.05
GENTLE_ATEMPO = 0.10
REWRITE = 0.20


@dataclass(frozen=True)
class SegmentTiming:
    segment_id: str
    source_ms: int
    target_ms: int
    deviation: float
    action: str  # accept | atempo | rewrite | regenerate
    forced_ratio: float | None = None

    @property
    def stretch_ratio(self) -> float:
        """Local atempo ratio (tempo > 1 speeds up). 1.0 unless atempo or forced."""
        if self.forced_ratio is not None:
            return self.forced_ratio
        if self.action != "atempo" or self.source_ms <= 0:
            return 1.0
        return self.target_ms / self.source_ms

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> SegmentTiming:
        return SegmentTiming(
            segment_id=str(data["segment_id"]),
            source_ms=int(data["source_ms"]),
            target_ms=int(data["target_ms"]),
            deviation=float(data["deviation"]),
            action=str(data["action"]),
            forced_ratio=(None if data.get("forced_ratio") is None else float(data["forced_ratio"])),
        )


def plan_timing(segment_id: str, source_ms: int, target_ms: int) -> SegmentTiming:
    if source_ms <= 0:
        raise ValueError("source_ms must be positive")
    dev = abs(target_ms - source_ms) / source_ms
    if dev <= ACCEPT:
        action = "accept"
    elif dev <= GENTLE_ATEMPO:
        action = "atempo"
    elif dev <= REWRITE:
        action = "rewrite"
    else:
        action = "regenerate"
    return SegmentTiming(segment_id, source_ms, target_ms, dev, action)


def plan_project(project: DubbingProject) -> list[SegmentTiming]:
    """Plan every segment from alignment timings (project order)."""
    timings: list[SegmentTiming] = []
    for seg in project.segments:
        target = seg.target_audio_duration_ms
        if target is None:
            raise ValueError(f"segment {seg.id}: align before timing")
        timings.append(plan_timing(seg.id, seg.source_duration_ms, target))
    return timings


def apply_timings(project: DubbingProject, timings: list[SegmentTiming]) -> DubbingProject:
    """Mark timed segments (status TIMED). Placements stay at source starts."""
    by_id = {t.segment_id: t for t in timings}
    if set(by_id) != {s.id for s in project.segments}:
        raise ValueError("apply_timings: timing count/id mismatch")
    for seg in project.segments:
        if seg.status != SegmentStatus.FAILED:
            seg.status = SegmentStatus.TIMED
    return project


def rewrite_ids(timings: list[SegmentTiming]) -> list[str]:
    """Segments for the Flash-Lite rewrite batch (PLAN section 24)."""
    return [t.segment_id for t in timings if t.action == "rewrite"]


def regenerate_ids(timings: list[SegmentTiming]) -> list[str]:
    """Segments needing chunk-level TTS regeneration (PLAN section 25)."""
    return [t.segment_id for t in timings if t.action == "regenerate"]


def save_timings(timings: list[SegmentTiming], path: Path) -> Path:
    """Persist segment-timing.json (PLAN section 33 artifact)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([t.to_dict() for t in timings], indent=2), encoding="utf-8")
    return path


def load_timings(path: Path) -> list[SegmentTiming]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["timings"] if isinstance(data, dict) else data
    return [SegmentTiming.from_dict(t) for t in items]


def fit_segments_atempo(
    ffmpeg_path: Path,
    timings_by_id: dict[str, SegmentTiming],
    src_by_id: dict[str, Path],
    work_dir: Path,
    *,
    enforce_fit: bool = False,
    max_safe_speedup: float = 1.30,
) -> dict[str, Path]:
    """Apply local atempo where planned; copy otherwise.

    When enforce_fit is True, any segment whose target_ms > source_ms is
    speed-adjusted up to max_safe_speedup so it does not collide with the next segment.
    """
    from app.errors import InputMediaError, OutputError
    from app.ffmpeg import _build_atempo_chain

    work_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for seg_id, src in src_by_id.items():
        dst = work_dir / f"{seg_id}.fitted.wav"
        if not src.exists():
            raise InputMediaError(f"segment {seg_id}: missing {src}")
        tmp_src: Path | None = None
        try:
            if src.resolve() == dst.resolve():
                tmp_src = dst.with_name(f"{seg_id}.in.tmp.wav")
                tmp_src.write_bytes(src.read_bytes())
                src = tmp_src
        except OSError:
            pass

        timing = timings_by_id.get(seg_id)
        if enforce_fit and timing:
            if timing.stretch_ratio != 1.0:
                ratio = min(timing.stretch_ratio, max_safe_speedup)
            elif timing.target_ms > timing.source_ms:
                ratio = min(timing.target_ms / timing.source_ms, max_safe_speedup)
            else:
                ratio = 1.0
        else:
            ratio = timing.stretch_ratio if timing else 1.0

        # Avoid micro speedups that make no audible difference (< 1.5%)
        if 0.985 <= ratio <= 1.015:
            ratio = 1.0
        try:
            if ratio == 1.0:
                if tmp_src is not None:
                    # dst already has the bytes
                    pass
                else:
                    dst.write_bytes(src.read_bytes())
                out[seg_id] = dst
                continue
            if ffmpeg_path is None or not Path(ffmpeg_path).exists():
                if shutil.which(str(ffmpeg_path)) is None:
                    raise OutputError(f"segment {seg_id}: ffmpeg not found for atempo fit")
            chain = _build_atempo_chain(ratio)
            cmd = [
                str(ffmpeg_path),
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-filter:a",
                chain,
                "-y",
                "-f",
                "wav",
                str(dst),
            ]
            result = SubprocessManager.run_tracked(cmd)
            if result.returncode != 0:
                raise OutputError(f"segment {seg_id}: atempo failed: {result.stderr}")
            out[seg_id] = dst
        finally:
            if tmp_src is not None and tmp_src.exists():
                try:
                    tmp_src.unlink()
                except OSError:
                    pass
    return out
