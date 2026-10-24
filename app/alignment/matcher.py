"""Local sequence alignment: known translation vs transcribed words.

Normalized token matching + sequence matching + monotonic alignment.
No AI calls (PLAN section 20).

Flow: TTS chunks are concatenated into one artifact, transcribed once
with gemini-3.5-transcribe, then this module maps every translated
segment to its word span in that transcript, yielding real audio
start/end per segment ID (PLAN sections 18-21).
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, WordTimestamp
from app.translation.diacritics import strip_diacritics

# Arabic presentation variants that STT models often emit instead of the
# Persian forms present in the translated script. Normalized so token
# matching is not defeated by script variants.
_ARABIC_TO_PERSIAN = str.maketrans(
    {
        "\u064a": "\u06cc",  # Arabic Yeh -> Persian Yeh
        "\u0643": "\u06a9",  # Arabic Kaf -> Persian Keh
        "\u0629": "\u0647",  # Teh Marbuta -> Heh
        "\u0649": "\u06cc",  # Alef Maksura -> Persian Yeh
        "\u06c0": "\u0647",  # Heh with Yeh above -> Heh
        "\u0624": "\u0648",  # Waw with Hamza -> Waw
        "\u0626": "\u06cc",  # Yeh with Hamza -> Yeh
        "\u0625": "\u0627",  # Alef with Hamza below -> Alef
        "\u0623": "\u0627",  # Alef with Hamza above -> Alef
    }
)

# Invisible formatting characters (ZWNJ, ZWJ, BOM, LRM, RLM, etc.)
# STT models emit words without ZWNJ (e.g. 'میکنیم' vs 'می‌کنیم'),
# so stripping these ensures accurate lexical alignment.
_ZERO_WIDTH_CHARS = re.compile(r"[\u200b-\u200f\ufeff\u00ad]")


def normalize_token(tok: str) -> str:
    tok = strip_diacritics(tok)
    tok = _ZERO_WIDTH_CHARS.sub("", tok)
    tok = unicodedata.normalize("NFKC", tok.strip().lower())
    tok = tok.translate(_ARABIC_TO_PERSIAN)
    tok = re.sub(r"^[\W_]+|[\W_]+$", "", tok)
    return tok


def tokenize(text: str) -> list[str]:
    return [t for t in (normalize_token(w) for w in text.split()) if t]


@dataclass(frozen=True)
class SegmentAudioTiming:
    segment_id: str
    start_ms: int
    end_ms: int
    confidence: float


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize_token(a), normalize_token(b)).ratio()


def _interpolate(anchors: dict[int, float], pos: int) -> float:
    """Linear interpolation of hyp position for a ref position."""
    if pos in anchors:
        return anchors[pos]
    keys = sorted(anchors)
    lo = max(k for k in keys if k < pos)
    hi = min(k for k in keys if k > pos)
    lo_v, hi_v = anchors[lo], anchors[hi]
    if hi == lo:
        return lo_v
    return lo_v + (hi_v - lo_v) * (pos - lo) / (hi - lo)


def align_segments(
    segment_texts: list[tuple[str, str]],
    words: list[WordTimestamp],
) -> list[SegmentAudioTiming]:
    """Map each (segment_id, translated_text) to its word span.

    Args:
        segment_texts: translated segments in transcript order.
        words: target-transcript words in time order (one STT pass).

    Returns:
        One SegmentAudioTiming per segment, in input order, monotonic
        and non-overlapping in time.

    Raises:
        ValueError: on empty inputs or empty/unnormalizable segment text.
    """
    if not segment_texts:
        raise ValueError("align_segments: no segments given")
    if not words:
        raise ValueError("align_segments: target transcript has no words")
    for seg_id, text in segment_texts:
        if not text or not text.strip():
            raise ValueError(f"align_segments: segment {seg_id} has empty text")

    # Reference token stream (known translations) with per-segment spans.
    ref: list[str] = []
    spans: list[tuple[int, int]] = []
    for _seg_id, text in segment_texts:
        toks = tokenize(text)
        if not toks:
            raise ValueError(f"align_segments: segment {_seg_id} has no alignable tokens")
        spans.append((len(ref), len(ref) + len(toks)))
        ref.extend(toks)

    # Hypothesis token stream (actual transcription), keeping word indices
    # so timing lookup survives normalization that drops tokens.
    hyp: list[str] = []
    hyp_word: list[int] = []
    for i, w in enumerate(words):
        t = normalize_token(w.word)
        if t:
            hyp.append(t)
            hyp_word.append(i)
    if not hyp:
        raise ValueError("align_segments: target transcript has no alignable tokens")

    matcher = difflib.SequenceMatcher(None, ref, hyp, autojunk=False)
    anchors: dict[int, float] = {0: 0.0, len(ref): float(len(hyp))}
    for tag, a1, a2, b1, _b2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(a2 - a1):
                anchors[a1 + k] = float(b1 + k)

    # Ref-token span -> hyp-token span per segment, monotonic in time.
    hyp_spans: list[tuple[int, int]] = []
    prev_end = 0
    for start, end in spans:
        hs = max(prev_end, min(len(hyp), int(round(_interpolate(anchors, start)))))
        he = max(hs, min(len(hyp), int(round(_interpolate(anchors, end)))))
        hyp_spans.append((hs, he))
        prev_end = he

    # Hyp-token span -> milliseconds. Empty spans (TTS skipped the
    # segment) are filled from neighboring anchors in a second pass.
    starts: list[int] = [0] * len(segment_texts)
    ends: list[int] = [0] * len(segment_texts)
    confs: list[float] = [0.0] * len(segment_texts)
    for i, (hs, he) in enumerate(hyp_spans):
        if he > hs:
            first = words[hyp_word[hs]]
            last = words[hyp_word[he - 1]]
            starts[i], ends[i] = first.start_ms, max(first.start_ms + 1, last.end_ms)
            seg_toks = ref[spans[i][0] : spans[i][1]]
            slice_toks = hyp[hs:he]
            confs[i] = difflib.SequenceMatcher(None, seg_toks, slice_toks).ratio()
    for i, (hs, he) in enumerate(hyp_spans):
        if he > hs:
            continue
        prev_end_ms = ends[i - 1] if i > 0 else 0
        next_start_ms = 0
        for j in range(i + 1, len(segment_texts)):
            if hyp_spans[j][1] > hyp_spans[j][0]:
                next_start_ms = starts[j]
                break
        else:
            next_start_ms = words[-1].end_ms
        starts[i] = prev_end_ms
        ends[i] = max(prev_end_ms, next_start_ms)
        confs[i] = 0.0

    return [
        SegmentAudioTiming(segment_id=seg_id, start_ms=starts[i], end_ms=ends[i], confidence=confs[i])
        for i, (seg_id, _text) in enumerate(segment_texts)
    ]


def apply_alignment(project: DubbingProject, timings: list[SegmentAudioTiming]) -> DubbingProject:
    """Fill target_audio_* + confidence on the project (status ALIGNED)."""
    by_id = {t.segment_id: t for t in timings}
    if set(by_id) != {s.id for s in project.segments}:
        raise ValueError(
            "apply_alignment: timing count/id mismatch "
            f"(expected {sorted(s.id for s in project.segments)}, "
            f"got {sorted(by_id)})"
        )
    for seg in project.segments:
        t = by_id[seg.id]
        seg.target_audio_start_ms = t.start_ms
        seg.target_audio_end_ms = t.end_ms
        seg.alignment_confidence = t.confidence
        seg.status = SegmentStatus.ALIGNED
    return project
