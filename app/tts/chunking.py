"""Group translated segments into 150-180s chunks (PLAN sections 14-16).

Respect speaker/sentence boundaries; optimize chunk_duration +
speaker continuity + sentence completeness. Full planner in Phase 4.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.models import DubbingProject, DubbingSegment

TARGET_MIN_S = 150.0
TARGET_MAX_S = 180.0


def speaker_voice_map_for_project(project: DubbingProject | None) -> dict[str, str] | None:
    """Return {speaker_id: voice_name} when a project has multi-speaker voices."""
    if project is None or not project.speaker_voices:
        return None
    if len(project.speaker_voices) < 2:
        return None
    return {spk: vp.voice_name for spk, vp in project.speaker_voices.items()}


@dataclass(frozen=True)
class TTSChunk:
    chunk_id: str
    segments: list[str]
    estimated_s: float


def estimate_segment_seconds(seg: DubbingSegment) -> float:
    """Advisory estimate until real TTS timings arrive (Phase 5)."""
    return seg.source_duration_ms / 1000.0


def plan_chunks(
    segments: list[DubbingSegment],
    *,
    target_min_s: float = TARGET_MIN_S,
    target_max_s: float = TARGET_MAX_S,
    speaker_voice_map: dict[str, str] | None = None,
) -> list[TTSChunk]:
    chunks: list[TTSChunk] = []
    cur: list[DubbingSegment] = []
    cur_s = 0.0
    idx = 1
    for seg in segments:
        dur = estimate_segment_seconds(seg)
        boundary_score = 0
        if cur and seg.speaker_id != cur[-1].speaker_id:
            boundary_score += 3
        split_now = False
        if cur and cur_s + dur > target_max_s:
            if cur_s >= target_min_s:
                split_now = True
            elif boundary_score >= 3 and cur_s >= target_min_s:
                split_now = True
        if split_now:
            chunks.append(TTSChunk(f"chunk-{idx:03d}", [s.id for s in cur], cur_s))
            idx += 1
            cur, cur_s = [], 0.0
        cur.append(seg)
        cur_s += dur
    if cur:
        chunks.append(TTSChunk(f"chunk-{idx:03d}", [s.id for s in cur], cur_s))
    if speaker_voice_map is None:
        speaker_voice_map = {}
    final_chunks = []
    for chunk in chunks:
        seg_ids = chunk.segments
        segs_in_chunk = [s for s in segments if s.id in seg_ids]
        voices_used = {speaker_voice_map.get(s.speaker_id, s.speaker_id) for s in segs_in_chunk}
        if len(voices_used) > 1:
            sub: list[DubbingSegment] = []
            sub_idx = 1
            for s in segs_in_chunk:
                if sub and s.speaker_id != sub[-1].speaker_id:
                    final_chunks.append(
                        TTSChunk(
                            f"chunk-{chunk.chunk_id}-{sub_idx:02d}",
                            [x.id for x in sub],
                            sum(estimate_segment_seconds(x) for x in sub),
                        )
                    )
                    sub_idx += 1
                    sub = [s]
                else:
                    sub.append(s)
            if sub:
                final_chunks.append(
                    TTSChunk(
                        f"chunk-{chunk.chunk_id}-{sub_idx:02d}",
                        [x.id for x in sub],
                        sum(estimate_segment_seconds(x) for x in sub),
                    )
                )
        else:
            final_chunks.append(chunk)
    return final_chunks
