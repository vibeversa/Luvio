"""Unit tests for v2 transcription provider response parsing and segmentation."""

from __future__ import annotations

from datetime import timedelta
import pytest

from app.domain.models import WordTimestamp
from app.transcription.providers.gemini_transcribe import (
    _parse_offset,
    words_from_response,
)
from app.transcription.segmentation import build_segments


class _DummyProtoDuration:
    def __init__(self, seconds: int, nanos: int) -> None:
        self.seconds = seconds
        self.nanos = nanos


def test_parse_offset_various_formats():
    assert _parse_offset(None) == 0
    assert _parse_offset(1.242) == 1242
    assert _parse_offset(1242) == 1242
    assert _parse_offset("1.242s") == 1242
    assert _parse_offset("0s") == 0
    assert _parse_offset("500ms") == 500
    assert _parse_offset("1.5") == 1500
    assert _parse_offset(timedelta(seconds=2, milliseconds=300)) == 2300
    assert _parse_offset(_DummyProtoDuration(seconds=3, nanos=400_000_000)) == 3400
    assert _parse_offset("invalid") == 0


def test_words_from_response_sdk_parts_audio_transcription():
    from google.genai import types

    t1 = types.Transcription(
        speaker_label="speaker_0",
        words=[
            types.WordInfo(word="Hello", start_offset="0.0s", end_offset="0.5s"),
            types.WordInfo(word="world", start_offset="0.6s", end_offset="1.0s"),
        ],
    )
    t2 = types.Transcription(
        speaker_label="speaker_1",
        words=[
            types.WordInfo(word="Welcome", start_offset="1.2s", end_offset="1.8s"),
        ],
    )
    p1 = types.Part(audio_transcription=t1)
    p2 = types.Part(audio_transcription=t2)
    c = types.Content(parts=[p1, p2])
    cand = types.Candidate(content=c)
    resp = types.GenerateContentResponse(candidates=[cand])

    words = words_from_response(resp)
    assert len(words) == 3
    assert words[0] == WordTimestamp(word="Hello", start_ms=0, end_ms=500, speaker="speaker_0")
    assert words[1] == WordTimestamp(word="world", start_ms=600, end_ms=1000, speaker="speaker_0")
    assert words[2] == WordTimestamp(word="Welcome", start_ms=1200, end_ms=1800, speaker="speaker_1")


def test_words_from_response_dict_payload():
    payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "audio_transcription": {
                                "speaker_label": "speaker_1",
                                "words": [
                                    {"word": "Testing", "start_offset": "0.1s", "end_offset": "0.5s"},
                                    {"word": "dict", "start_offset": "0.5s", "end_offset": "0.5s"},  # zero duration
                                ],
                            }
                        }
                    ]
                }
            }
        ]
    }
    words = words_from_response(payload)
    assert len(words) == 2
    assert words[0].word == "Testing"
    assert words[0].start_ms == 100
    assert words[0].end_ms == 500
    assert words[0].speaker == "speaker_1"

    # Verify zero-duration word was bumped to positive duration
    assert words[1].word == "dict"
    assert words[1].start_ms == 500
    assert words[1].end_ms > words[1].start_ms


def test_words_from_response_rejects_text_without_timestamps():
    from app.errors import TranscriptionTimingError

    payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "Fallback without word timestamps."}
                    ]
                }
            }
        ]
    }
    with pytest.raises(TranscriptionTimingError):
        words_from_response(payload)


def test_build_segments_guarantees_positive_duration():
    words = [
        WordTimestamp(word="One", start_ms=0, end_ms=0, speaker="spk_1"),
    ]
    segments = build_segments(words)
    assert len(segments) == 1
    assert segments[0].end_ms > segments[0].start_ms
    assert segments[0].source_duration_ms > 0


def test_build_segments_multi_speaker_and_merge():
    words = [
        WordTimestamp(word="Hello", start_ms=0, end_ms=500, speaker="spk_1"),
        WordTimestamp(word="there", start_ms=510, end_ms=1000, speaker="spk_1"),
        WordTimestamp(word="Hi", start_ms=1100, end_ms=1400, speaker="spk_2"),
    ]
    segments = build_segments(words, min_ms=500)
    assert len(segments) == 2
    assert segments[0].speaker_id == "spk_1"
    assert segments[1].speaker_id == "spk_2"
    for s in segments:
        assert s.end_ms > s.start_ms
