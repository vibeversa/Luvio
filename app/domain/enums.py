"""V2 pipeline states and segment statuses (PLAN sections 31, 46)."""

from __future__ import annotations

from enum import Enum


class SegmentStatus(str, Enum):
    """Lifecycle of a single DubbingSegment."""

    PENDING = "pending"
    TRANSCRIBED = "transcribed"
    TRANSLATED = "translated"
    SYNTHESIZED = "synthesized"
    ALIGNED = "aligned"
    TIMED = "timed"
    DONE = "done"
    FAILED = "failed"
    NEEDS_REWRITE = "needs_rewrite"


class PipelineMode(str, Enum):
    """Selectable dubbing pipeline workflows."""

    REGULAR = "regular"
    LIVE_SEGMENTED = "live_segmented"
    LIVE_TRANSLATE = "live_translate"


PIPELINE_MODE_VALUES: tuple[str, ...] = tuple(m.value for m in PipelineMode)


class PipelineState(str, Enum):
    """Resumable job stages (PLAN section 46).

    Order matters: runner executes stages in STAGE_ORDER and skips any
    stage already listed in the manifest's completed_stages.
    """

    DOWNLOADING = "DOWNLOADING"
    SOURCE_READY = "SOURCE_READY"
    TRANSCRIBED = "TRANSCRIBED"
    SEGMENTED = "SEGMENTED"
    TRANSLATED = "TRANSLATED"
    TTS_PARTIAL = "TTS_PARTIAL"
    ALIGNED = "ALIGNED"
    TIMED = "TIMED"
    MIXED = "MIXED"
    RENDERED = "RENDERED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


STAGE_ORDER: tuple[PipelineState, ...] = (
    PipelineState.SOURCE_READY,
    PipelineState.TRANSCRIBED,
    PipelineState.SEGMENTED,
    PipelineState.TRANSLATED,
    PipelineState.TTS_PARTIAL,
    PipelineState.ALIGNED,
    PipelineState.TIMED,
    PipelineState.MIXED,
    PipelineState.RENDERED,
    PipelineState.COMPLETED,
)
