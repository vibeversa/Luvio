"""Tests for polyphonic multi-speaker overlapping audio support."""

from __future__ import annotations

import json
import struct

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment, WordTimestamp
from app.dubbing import DubbingProject as LegacyDubbingProject
from app.dubbing import DubbingSegment as LegacyDubbingSegment
from app.media.mixing import assemble_dialogue_track
from app.media.onset import calculate_segment_placements
from app.quality.checks import check_transcript
from app.transcription.segmentation import build_segments


def _seg(
    sid: str,
    start_ms: int,
    end_ms: int,
    speaker: str = "spk_1",
    source_text: str = "hello",
) -> DubbingSegment:
    return DubbingSegment(
        id=sid,
        start_ms=start_ms,
        end_ms=end_ms,
        speaker_id=speaker,
        source_text=source_text,
        status=SegmentStatus.TRANSCRIBED,
    )


class TestPolyphonicDubbingModels:
    def test_allows_overlapping_segments_for_different_speakers(self):
        # Speaker 1: 1000ms -> 3000ms
        # Speaker 2: 2000ms -> 4000ms (overlaps by 1000ms)
        s1 = _seg("S0001", 1000, 3000, speaker="spk_1")
        s2 = _seg("S0002", 2000, 4000, speaker="spk_2")
        proj = DubbingProject(project_id="test_poly", source_media="vid.mp4", segments=[s1, s2])
        assert len(proj.segments) == 2

    def test_rejects_overlapping_segments_for_same_speaker(self):
        # Same speaker overlapping must still raise ValueError
        s1 = _seg("S0001", 1000, 3000, speaker="spk_1")
        s2 = _seg("S0002", 2500, 4500, speaker="spk_1")
        with pytest.raises(ValueError, match="overlapping segments"):
            DubbingProject(project_id="test_poly", source_media="vid.mp4", segments=[s1, s2])

    def test_legacy_dubbing_project_allows_multi_speaker_overlap(self):
        s1 = LegacyDubbingSegment(id="S0001", source_start=1.0, source_end=3.0, speaker_id="spk_1")
        s2 = LegacyDubbingSegment(id="S0002", source_start=2.0, source_end=4.0, speaker_id="spk_2")
        proj = LegacyDubbingProject(project_id="test_legacy", source_media="vid.mp4", segments=[s1, s2])
        assert len(proj.segments) == 2

    def test_legacy_dubbing_project_rejects_same_speaker_overlap(self):
        s1 = LegacyDubbingSegment(id="S0001", source_start=1.0, source_end=3.0, speaker_id="spk_1")
        s2 = LegacyDubbingSegment(id="S0002", source_start=2.0, source_end=4.0, speaker_id="spk_1")
        with pytest.raises(ValueError, match="overlapping segments"):
            LegacyDubbingProject(project_id="test_legacy", source_media="vid.mp4", segments=[s1, s2])


class TestPolyphonicMixing:
    def test_assemble_dialogue_track_sums_overlapping_samples(self):
        # 1-second track at 8000Hz (8000 samples)
        # Segment 1: start at 0.1s (sample 800), 4 samples: [100, 200, 300, 400]
        # Segment 2: start at 0.10025s (sample 802), 4 samples: [50, 60, 70, 80]
        # Overlapping indices 802 and 803 should be summed:
        # index 800: 100
        # index 801: 200
        # index 802: 300 + 50 = 350
        # index 803: 400 + 60 = 460
        # index 804: 70
        # index 805: 80
        pcm_1 = struct.pack("<4h", 100, 200, 300, 400)
        pcm_2 = struct.pack("<4h", 50, 60, 70, 80)
        segments = [(0.1, pcm_1), (0.10025, pcm_2)]

        track = assemble_dialogue_track(1.0, segments, sample_rate=8000)
        assert len(track) == 16000  # 8000 samples * 2 bytes
        samples = struct.unpack("<8000h", track)

        assert samples[800] == 100
        assert samples[801] == 200
        assert samples[802] == 350
        assert samples[803] == 460
        assert samples[804] == 70
        assert samples[805] == 80
        assert samples[0] == 0

    def test_assemble_dialogue_track_clamps_on_clipping(self):
        pcm_1 = struct.pack("<2h", 25000, -25000)
        pcm_2 = struct.pack("<2h", 20000, -20000)
        # 25000 + 20000 = 45000 -> clamped to 32767
        # -25000 + -20000 = -45000 -> clamped to -32768
        segments = [(0.0, pcm_1), (0.0, pcm_2)]
        track = assemble_dialogue_track(0.5, segments, sample_rate=8000)
        samples = struct.unpack("<4000h", track)
        assert samples[0] == 32767
        assert samples[1] == -32768

    def test_assemble_dialogue_track_clips_negative_start_without_tail_corruption(self):
        # 10 samples at 10Hz = 1.0s
        # Segment 1 starts at -0.2s (sample -2), 4 samples: [10, 20, 30, 40] -> [30, 40] at [0, 1]
        # Segment 2 starts at 0.1s (sample 1), 2 samples: [100, 200] -> overlaps at sample 1
        pcm_1 = struct.pack("<4h", 10, 20, 30, 40)
        pcm_2 = struct.pack("<2h", 100, 200)
        track = assemble_dialogue_track(1.0, [(-0.2, pcm_1), (0.1, pcm_2)], sample_rate=10)
        samples = struct.unpack("<10h", track)
        assert samples[0] == 30
        assert samples[1] == 140
        assert samples[2] == 200
        # Tail must stay silent (no negative-index wraparound)
        assert samples[3:] == (0,) * 7


class TestPolyphonicSegmentation:
    def test_build_segments_preserves_speaker_overlap_without_error(self):
        words = [
            WordTimestamp(word="Hello", start_ms=1000, end_ms=1500, speaker="spk_1"),
            WordTimestamp(word="world.", start_ms=1600, end_ms=2500, speaker="spk_1"),
            # Speaker 2 begins at 2000ms while Speaker 1 is still talking
            WordTimestamp(word="Hey", start_ms=2000, end_ms=2800, speaker="spk_2"),
            WordTimestamp(word="there.", start_ms=2900, end_ms=3500, speaker="spk_2"),
        ]
        segments = build_segments(words)
        assert len(segments) == 2
        # Verify both segments exist and overlap
        spk1_seg = next(s for s in segments if s.speaker_id == "spk_1")
        spk2_seg = next(s for s in segments if s.speaker_id == "spk_2")
        assert spk2_seg.start_ms < spk1_seg.end_ms
        # Passing these segments to DubbingProject should succeed
        proj = DubbingProject(project_id="test_poly_seg", source_media="vid.mp4", segments=segments)
        assert len(proj.segments) == 2

    def test_build_segments_clamps_same_speaker_timestamp_jitter(self):
        # Same speaker words with overlapping timestamps due to STT jitter
        words = [
            WordTimestamp(word="Sentence", start_ms=1000, end_ms=3000, speaker="spk_1"),
            WordTimestamp(word="one.", start_ms=2800, end_ms=4500, speaker="spk_1"),
            WordTimestamp(word="Sentence", start_ms=4000, end_ms=6000, speaker="spk_1"),
            WordTimestamp(word="two.", start_ms=5900, end_ms=8000, speaker="spk_1"),
        ]
        segments = build_segments(words, max_ms=4000)
        # Segments within spk_1 must not overlap
        ordered = sorted(segments, key=lambda s: s.start_ms)
        for a, b in zip(ordered, ordered[1:]):
            assert b.start_ms >= a.end_ms
        proj = DubbingProject(project_id="test_jitter", source_media="vid.mp4", segments=segments)
        assert len(proj.segments) >= 1

    def test_build_segments_keeps_interleaved_speaker_words_intact(self):
        # Word start times genuinely interleave between spk_1 and spk_2
        words = [
            WordTimestamp(word="Hello", start_ms=1000, end_ms=1500, speaker="spk_1"),
            WordTimestamp(word="Hey", start_ms=1200, end_ms=1700, speaker="spk_2"),
            WordTimestamp(word="world.", start_ms=1600, end_ms=2500, speaker="spk_1"),
            WordTimestamp(word="there.", start_ms=1800, end_ms=2400, speaker="spk_2"),
        ]
        segments = build_segments(words)
        assert len(segments) == 2
        spk1_seg = next(s for s in segments if s.speaker_id == "spk_1")
        spk2_seg = next(s for s in segments if s.speaker_id == "spk_2")
        assert spk1_seg.source_text == "Hello world."
        assert spk2_seg.source_text == "Hey there."
        assert (spk1_seg.start_ms, spk1_seg.end_ms) == (1000, 2500)
        assert (spk2_seg.start_ms, spk2_seg.end_ms) == (1200, 2400)


class TestPolyphonicChecksAndOnset:
    def test_check_transcript_allows_cross_speaker_overlap_and_flags_same_speaker(self):
        cross_speaker = [
            WordTimestamp(word="Hello", start_ms=1000, end_ms=2000, speaker="spk_1"),
            WordTimestamp(word="Hey", start_ms=1500, end_ms=2500, speaker="spk_2"),
        ]
        assert check_transcript(cross_speaker) == []

        same_speaker = [
            WordTimestamp(word="Hello", start_ms=1000, end_ms=2000, speaker="spk_1"),
            WordTimestamp(word="world", start_ms=1500, end_ms=2500, speaker="spk_1"),
        ]
        assert check_transcript(same_speaker) == ["overlapping timestamps"]

    def test_calculate_segment_placements_filters_words_by_speaker(self, tmp_path):
        s1 = _seg("S0001", 1000, 3000, speaker="spk_1")
        s2 = _seg("S0002", 1000, 3000, speaker="spk_2")
        proj = DubbingProject(project_id="test_onset", source_media="vid.mp4", segments=[s1, s2])
        transcript = tmp_path / "words.json"
        transcript.write_text(
            json.dumps(
                [
                    {"word": "Early", "start_ms": 1050, "end_ms": 1400, "speaker": "spk_1"},
                    {"word": "Late", "start_ms": 1600, "end_ms": 2000, "speaker": "spk_2"},
                ]
            ),
            encoding="utf-8",
        )
        placements = calculate_segment_placements(
            proj,
            {"S0001": 500, "S0002": 500},
            source_audio_path=None,
            transcript_path=transcript,
        )
        assert placements["S0001"] == 1050
        assert placements["S0002"] == 1600
