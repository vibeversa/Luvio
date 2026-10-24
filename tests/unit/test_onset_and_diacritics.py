"""Unit tests for onset detection, vibe inheritance, and Persian diacritics."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from app.domain.models import DubbingProject, DubbingSegment, WordTimestamp
from app.media import mixing as m
from app.media.onset import calculate_segment_placements, detect_speech_onset_ms
from app.transcription.segmentation import build_segments
from app.translation.diacritics import (
    DAMMA,
    FATHA,
    SHADDA,
    apply_persian_diacritics,
    strip_diacritics,
)


def _create_wav(path: Path, duration_s: float, tone_start_s: float, tone_dur_s: float, rate: int = 16000) -> Path:
    """Create a test mono WAV with silence then a tone then silence."""
    total_samples = int(duration_s * rate)
    start_sample = int(tone_start_s * rate)
    end_sample = min(total_samples, int((tone_start_s + tone_dur_s) * rate))

    samples = [0] * total_samples
    for i in range(start_sample, end_sample):
        samples[i] = int(10000 * math.sin(2 * math.pi * 440 * (i - start_sample) / rate))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


class TestPersianDiacritics:
    def test_yekdast_vocalization(self):
        # User requirement 3: یکدست as یکدَست
        raw = "این تصویر کاملا یکدست و منظم است."
        vocalized = apply_persian_diacritics(raw)
        assert f"یکد{FATHA}ست" in vocalized
        assert strip_diacritics(vocalized) == raw

    def test_yek_dast_with_space(self):
        raw = "یک دست صدا ندارد"
        vocalized = apply_persian_diacritics(raw)
        assert f"یک د{FATHA}ست" in vocalized

    def test_common_ambiguous_words(self):
        raw = "پشت صحنه توجه مهم درصد مدل"
        vocalized = apply_persian_diacritics(raw)
        assert f"پ{DAMMA}شت" in vocalized
        assert f"ت{FATHA}و{FATHA}ج{SHADDA}ه" in vocalized
        assert f"م{DAMMA}ه{FATHA}م{SHADDA}" in vocalized
        assert f"د{FATHA}رص{FATHA}د" in vocalized
        assert f"م{DAMMA}د{FATHA}ل" in vocalized

    def test_already_vocalized_words_not_doubled(self):
        already = f"یکد{FATHA}ست"
        vocalized = apply_persian_diacritics(already)
        assert vocalized == already

    def test_strip_diacritics(self):
        vocalized = f"یکد{FATHA}ست و پ{DAMMA}شت"
        assert strip_diacritics(vocalized) == "یکدست و پشت"


class TestSpeechOnsetAndPlacement:
    def test_detect_delayed_speech_onset(self, tmp_path: Path):
        # 6-second audio: silence for 2.5s, then tone for 2.0s
        wav_path = _create_wav(tmp_path / "delayed.wav", duration_s=6.0, tone_start_s=2.5, tone_dur_s=2.0)
        onset_ms = detect_speech_onset_ms(wav_path, start_ms=0, end_ms=6000)
        # Onset should be detected close to 2500ms
        assert 2400 <= onset_ms <= 2650

    def test_detect_immediate_speech_onset_returns_zero(self, tmp_path: Path):
        # Tone starts immediately at 0.05s (< 300ms grace period)
        wav_path = _create_wav(tmp_path / "immediate.wav", duration_s=4.0, tone_start_s=0.05, tone_dur_s=2.0)
        onset_ms = detect_speech_onset_ms(wav_path, start_ms=0, end_ms=4000)
        assert onset_ms == 0

    def test_detect_silence_returns_zero(self, tmp_path: Path):
        wav_path = _create_wav(tmp_path / "silence.wav", duration_s=3.0, tone_start_s=3.0, tone_dur_s=0.0)
        onset_ms = detect_speech_onset_ms(wav_path, start_ms=0, end_ms=3000)
        assert onset_ms == 0

    def test_calculate_segment_placements_shifts_short_dialogue(self, tmp_path: Path):
        # 10s segment where dialogue starts at 4.0s (4000ms)
        wav_path = _create_wav(tmp_path / "source.wav", duration_s=10.0, tone_start_s=4.0, tone_dur_s=2.0)
        seg = DubbingSegment(
            id="S0001",
            start_ms=0,
            end_ms=10000,
            speaker_id="spk_1",
            source_text="Short dialogue at middle of segment.",
        )
        project = DubbingProject(project_id="p1", source_media="test.mp4", segments=[seg])
        # Dubbed audio is 2.5s (2500ms) long
        fitted_durations = {"S0001": 2500}

        placements = calculate_segment_placements(project, fitted_durations, source_audio_path=wav_path)
        # Should be placed around 4000ms instead of 0ms!
        assert 3900 <= placements["S0001"] <= 4100

    def test_calculate_segment_placements_caps_to_prevent_overflow(self, tmp_path: Path):
        # 10s segment where onset is detected at 8.0s, but TTS duration is 3.5s
        # 8.0s + 3.5s = 11.5s > 10.0s window. Max offset is 10000 - 3500 = 6500ms!
        wav_path = _create_wav(tmp_path / "source.wav", duration_s=10.0, tone_start_s=8.0, tone_dur_s=1.5)
        seg = DubbingSegment(
            id="S0001",
            start_ms=0,
            end_ms=10000,
            speaker_id="spk_1",
            source_text="Short dialogue near end of segment.",
        )
        project = DubbingProject(project_id="p1", source_media="test.mp4", segments=[seg])
        fitted_durations = {"S0001": 3500}

        placements = calculate_segment_placements(project, fitted_durations, source_audio_path=wav_path)
        # Must not exceed window end (10000 - 3500 = 6500ms)
        assert placements["S0001"] <= 6500

    def test_render_dialogue_track_respects_placements(self, tmp_path: Path):
        seg = DubbingSegment(
            id="S0001",
            start_ms=0,
            end_ms=10000,
            speaker_id="spk_1",
            source_text="Test",
        )
        project = DubbingProject(project_id="p1", source_media="test.mp4", segments=[seg])
        fitted_wav = _create_wav(tmp_path / "fitted.wav", duration_s=2.0, tone_start_s=0.0, tone_dur_s=2.0)
        fitted = {"S0001": fitted_wav}

        # Placed at 4000ms
        out_wav = m.render_dialogue_track(
            project,
            fitted,
            tmp_path / "dialogue.wav",
            total_duration_ms=10000,
            placements_ms={"S0001": 4000},
        )
        pcm, rate = m.read_wav(out_wav)
        # At 1000ms should be silent
        assert m._samples_at(pcm, rate, 1000) < 100
        # At 4500ms should have dialogue audio
        assert m._samples_at(pcm, rate, 4500) > 1000

    def test_speech_windows_covers_placed_audio_and_source(self):
        seg = DubbingSegment(
            id="S0001",
            start_ms=1000,
            end_ms=10000,
            speaker_id="spk_1",
            source_text="Test",
        )
        project = DubbingProject(project_id="p1", source_media="test.mp4", segments=[seg])
        windows = m.speech_windows_ms(
            project,
            fitted_durations_ms={"S0001": 2000},
            placements_ms={"S0001": 5000},
            tail_padding_ms=150,
        )
        assert len(windows) == 1
        # Start should be min(seg.start_ms, placed_start) = 1000
        assert windows[0][0] == 1000
        # End should cover max(seg.end_ms, placed_start + dur) + 150 = 10000 + 150 = 10150
        assert windows[0][1] == 10150


class TestSegmentationGapMergeProtection:
    def test_does_not_merge_across_large_silence_gap(self):
        # Two short words separated by 4 seconds of silence: 0-500ms, then 4500-5000ms
        words = [
            WordTimestamp(word="One", start_ms=0, end_ms=500, speaker="spk_1"),
            WordTimestamp(word="Two", start_ms=4500, end_ms=5000, speaker="spk_1"),
        ]
        # Should NOT merge across the 4000ms gap into a single 5000ms segment!
        segments = build_segments(words, silence_threshold_ms=500)
        assert len(segments) == 2
        assert segments[0].start_ms == 0
        assert segments[0].end_ms == 500
        assert segments[1].start_ms == 4500
        assert segments[1].end_ms == 5000

    def test_merges_across_short_gap(self):
        # Two words with 100ms pause
        words = [
            WordTimestamp(word="One", start_ms=0, end_ms=500, speaker="spk_1"),
            WordTimestamp(word="Two", start_ms=600, end_ms=1100, speaker="spk_1"),
        ]
        segments = build_segments(words, silence_threshold_ms=500)
        assert len(segments) == 1
        assert segments[0].start_ms == 0
        assert segments[0].end_ms == 1100


class TestVibeInheritance:
    def test_context_to_voice_profile_incorporates_speaker_vibe(self):
        from app.content_classifier import VideoContext

        ctx = VideoContext(
            category="online_course",
            summary="Coding course",
            target_audience="Developers",
            tone_and_style="آموزشی روان",
            recommended_voice="Charon",
            audio_profile="Persian instructor",
            director_notes="Speak calmly.",
            translation_instruction="Instructive phrasing",
        )
        prof = ctx.to_voice_profile(speaker_vibe="witty and energetic tech explorer")
        assert "EMOTIONAL SYNC & VIBE" in prof.director_notes
        assert "witty and energetic tech explorer" in prof.director_notes
        assert "witty and energetic tech explorer" in prof.audio_profile
        assert prof.vibe == "witty and energetic tech explorer"
