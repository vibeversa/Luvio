"""Local rule-based segmenter (PLAN section 6). NO AI calls here.

Rules:
  speaker change            -> hard boundary
  sentence end              -> preferred boundary
  silence > threshold       -> boundary
  long segment (> max_ms)   -> split at best internal boundary
  very short segment        -> merge with neighbor

Target: ~2-8s per dubbing segment.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingSegment, WordTimestamp

MIN_SEGMENT_MS = 2000
MAX_SEGMENT_MS = 8000
MIN_MERGE_MS = 1200
SILENCE_THRESHOLD_MS = 500
SENTENCE_PAUSE_MS = 400
MIN_SENTENCE_PAUSE_SEGMENT_MS = 1000

SENTENCE_ENDINGS = frozenset(".!?;…。؟")


def _is_sentence_end(word: str) -> bool:
    w = word.rstrip()
    if not w:
        return False
    return w[-1] in SENTENCE_ENDINGS


@dataclass
class _Partial:
    words: list[WordTimestamp]
    start_ms: int = 0
    end_ms: int = 0
    speaker: str = "spk_1"

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def text(self) -> str:
        return " ".join(w.word for w in self.words).strip()


def _flush(
    partial: _Partial, seg_id: int, *, status: SegmentStatus = SegmentStatus.TRANSCRIBED
) -> DubbingSegment | None:
    if not partial.words:
        return None
    start = partial.start_ms
    end = max(partial.end_ms, start + 100)
    return DubbingSegment(
        id=f"S{seg_id:04d}",
        start_ms=start,
        end_ms=end,
        speaker_id=partial.speaker,
        source_text=partial.text(),
        status=status,
    )


def _best_split_index(words: list[WordTimestamp]) -> int:
    """Index after which to split an overlong buffer (1..len-1)."""
    n = len(words)
    if n < 2:
        return 1
    # Prefer sentence end closest to middle.
    mid = n // 2
    sent = [i for i, w in enumerate(words[:-1]) if _is_sentence_end(w.word)]
    if sent:
        return min(sent, key=lambda i: abs(i - mid)) + 1
    # Then largest inter-word gap.
    best, best_gap = mid, -1
    for i in range(n - 1):
        gap = words[i + 1].start_ms - words[i].end_ms
        if gap > best_gap:
            best_gap, best = gap, i + 1
    return max(1, min(n - 1, best))


def build_segments(
    words: list[WordTimestamp],
    *,
    min_ms: int = MIN_SEGMENT_MS,
    max_ms: int = MAX_SEGMENT_MS,
    silence_threshold_ms: int = SILENCE_THRESHOLD_MS,
) -> list[DubbingSegment]:
    """Convert raw word timestamps to ~2-8s dubbing segments.

    Segments are built per speaker track so overlapping (polyphonic) speech
    from multiple speakers never fragments another speaker's sentences.
    """
    if not words:
        return []

    words_by_speaker: dict[str, list[WordTimestamp]] = {}
    for w in words:
        words_by_speaker.setdefault(w.speaker, []).append(w)

    merged: list[DubbingSegment] = []
    for spk, spk_words in words_by_speaker.items():
        ordered = sorted(spk_words, key=lambda w: (w.start_ms, w.end_ms))
        raw: list[DubbingSegment] = []
        seg_id = 1
        cur = _Partial(
            words=[],
            start_ms=ordered[0].start_ms,
            end_ms=ordered[0].start_ms,
            speaker=spk,
        )

        def push_word(w: WordTimestamp) -> None:
            if not cur.words:
                cur.start_ms = w.start_ms
                cur.speaker = w.speaker
            cur.words.append(w)
            cur.end_ms = max(cur.end_ms, w.end_ms)

        def emit() -> None:
            nonlocal seg_id, cur
            seg = _flush(cur, seg_id)
            if seg is not None:
                raw.append(seg)
                seg_id += 1
            cur = _Partial(words=[], start_ms=0, end_ms=0, speaker=spk)

        for i, w in enumerate(ordered):
            push_word(w)
            if cur.duration_ms >= max_ms:
                split_at = _best_split_index(cur.words)
                head = cur.words[:split_at]
                tail = cur.words[split_at:]
                head_seg = _Partial(
                    words=head,
                    start_ms=head[0].start_ms,
                    end_ms=head[-1].end_ms,
                    speaker=head[0].speaker,
                )
                cur = head_seg
                emit()
                cur = _Partial(words=[], start_ms=0, end_ms=0, speaker=spk)
                for tw in tail:
                    push_word(tw)
                continue
            is_last = i == len(ordered) - 1
            gap = ordered[i + 1].start_ms - w.end_ms if not is_last else 0
            boundary = False
            if not is_last:
                if gap >= max(silence_threshold_ms * 2, 1000):
                    boundary = True  # large silence gap is a natural boundary
                elif (
                    _is_sentence_end(w.word)
                    and gap >= SENTENCE_PAUSE_MS
                    and cur.duration_ms >= MIN_SENTENCE_PAUSE_SEGMENT_MS
                ):
                    boundary = True  # sentence end followed by an audible pause
                elif gap > silence_threshold_ms and cur.duration_ms >= min_ms:
                    boundary = True
                elif _is_sentence_end(w.word) and cur.duration_ms >= min_ms:
                    boundary = True
                elif cur.duration_ms >= max_ms:
                    boundary = True
            if boundary or is_last:
                emit()

        # Merge very short segments with neighbor (prefer next, else previous).
        spk_merged: list[DubbingSegment] = []
        i = 0
        while i < len(raw):
            seg = raw[i]
            dur = seg.end_ms - seg.start_ms
            nxt_exists = i + 1 < len(raw)
            gap_to_nxt = (raw[i + 1].start_ms - seg.end_ms) if nxt_exists else 999999
            gap_from_prev = (seg.start_ms - spk_merged[-1].end_ms) if spk_merged else 999999
            ends_sentence_gap = _is_sentence_end(seg.source_text) and gap_to_nxt >= SENTENCE_PAUSE_MS
            prev_ends_sentence_gap = (
                bool(spk_merged)
                and _is_sentence_end(spk_merged[-1].source_text)
                and gap_from_prev >= SENTENCE_PAUSE_MS
            )
            if (
                dur < MIN_MERGE_MS
                and len(raw) > 1
                and nxt_exists
                and gap_to_nxt <= silence_threshold_ms
                and not ends_sentence_gap
            ):
                nxt = raw[i + 1]
                seg = DubbingSegment(
                    id=seg.id,
                    start_ms=seg.start_ms,
                    end_ms=max(nxt.end_ms, seg.start_ms + 100),
                    speaker_id=seg.speaker_id,
                    source_text=(seg.source_text + " " + nxt.source_text).strip(),
                    status=SegmentStatus.TRANSCRIBED,
                )
                i += 2
            elif dur < MIN_MERGE_MS and spk_merged and gap_from_prev <= silence_threshold_ms and not prev_ends_sentence_gap:
                prev = spk_merged.pop()
                seg = DubbingSegment(
                    id=prev.id,
                    start_ms=prev.start_ms,
                    end_ms=max(seg.end_ms, prev.start_ms + 100),
                    speaker_id=prev.speaker_id,
                    source_text=(prev.source_text + " " + seg.source_text).strip(),
                    status=SegmentStatus.TRANSCRIBED,
                )
                i += 1
            else:
                i += 1
            spk_merged.append(seg)

        # Ensure within-speaker segments are strictly monotonic and non-overlapping.
        ordered_spk = sorted(spk_merged, key=lambda s: s.start_ms)
        for a, b in zip(ordered_spk, ordered_spk[1:]):
            if b.start_ms < a.end_ms:
                a.end_ms = max(a.start_ms + 100, b.start_ms)
                if b.start_ms < a.end_ms:
                    b.start_ms = a.end_ms
                    b.end_ms = max(b.end_ms, b.start_ms + 100)
        merged.extend(ordered_spk)

    # Sort all segments by start time for consistent presentation
    merged.sort(key=lambda s: (s.start_ms, s.end_ms))
    for out_id, seg in enumerate(merged, 1):
        seg.id = f"S{out_id:04d}"
    return merged
