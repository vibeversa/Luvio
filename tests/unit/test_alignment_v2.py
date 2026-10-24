"""Phase 4 tests: target alignment (local only, no AI calls)."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from app.alignment import confidence as conf
from app.alignment.matcher import (
    align_segments,
    apply_alignment,
    normalize_token,
    tokenize,
)
from app.alignment.transcriber import (
    load_target_transcript,
    save_target_transcript,
    transcribe_target_audio,
)
from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment, WordTimestamp
from app.media import segment_audio


def _words(texts: list[str], start: int = 0, step: int = 400) -> list[WordTimestamp]:
    return [
        WordTimestamp(word=t, start_ms=start + i * step, end_ms=start + i * step + 300) for i, t in enumerate(texts)
    ]


def _project(targets: list[str]) -> DubbingProject:
    segs = [
        DubbingSegment(
            id=f"S{i + 1:04d}",
            start_ms=i * 3000,
            end_ms=i * 3000 + 2750,
            speaker_id="spk_1",
            source_text=f"source {i}",
            target_text=t,
            status=SegmentStatus.TRANSLATED,
        )
        for i, t in enumerate(targets)
    ]
    return DubbingProject(project_id="p1", source_media="in.mp4", segments=segs)


def test_normalize_persian_variants():
    assert normalize_token("می‌خواهم،") == normalize_token("مي‌خواهم")
    assert normalize_token("Hello!") == "hello"
    assert tokenize("  a  b ") == ["a", "b"]


def test_normalize_persian_zwnj_and_variants():
    assert normalize_token("می‌کنیم") == normalize_token("میکنیم")
    assert normalize_token("همین‌جا") == normalize_token("همینجا")
    assert normalize_token("کتاب‌ها") == normalize_token("کتابها")
    assert normalize_token("موسیٰ") == normalize_token("موسی")


def test_persian_zwnj_alignment_high_confidence():
    texts = [("S0118", "بعد اینجا اونو ارسال می‌کنیم و همین‌جا اونو تایید می‌کنیم")]
    words = _words(["بعد", "اینجا", "اون", "رو", "ارسال", "میکنیم", "و", "همینجا", "اون", "رو", "تایید", "میکنیم"])
    timings = align_segments(texts, words)
    assert timings[0].confidence > 0.60


def test_exact_match_recovers_timings():
    texts = [("S0001", "hello world"), ("S0002", "good night")]
    words = _words(["hello", "world", "good", "night"])
    timings = align_segments(texts, words)
    assert [(t.segment_id, t.start_ms, t.end_ms) for t in timings] == [
        ("S0001", 0, 700),
        ("S0002", 800, 1500),
    ]
    assert all(t.confidence == pytest.approx(1.0) for t in timings)


def test_paraphrase_stays_monotonic():
    texts = [("S0001", "the quick brown fox"), ("S0002", "jumps lazily")]
    # TTS dropped "brown", inserted "very", reordered nothing.
    words = _words(["the", "quick", "fox", "very", "jumps", "lazily"])
    timings = align_segments(texts, words)
    assert len(timings) == 2
    assert timings[0].end_ms <= timings[1].start_ms or (timings[0].end_ms <= timings[1].end_ms)
    assert timings[0].start_ms < timings[0].end_ms
    assert timings[1].start_ms < timings[1].end_ms
    assert timings[1].confidence > 0.5


def test_persian_script_variants_align():
    texts = [("S0001", "امروز می‌خواهیم صحبت کنیم")]
    words = _words(["امروز", "مي‌خواهيم", "صحبت", "کنيم"])  # Arabic yeh/kaf
    timings = align_segments(texts, words)
    assert timings[0].confidence == pytest.approx(1.0)


def test_empty_inputs_rejected():
    with pytest.raises(ValueError):
        align_segments([], _words(["a"]))
    with pytest.raises(ValueError):
        align_segments([("S0001", "hi")], [])
    with pytest.raises(ValueError, match="empty text"):
        align_segments([("S0001", "   ")], _words(["hi"]))


def test_apply_alignment_sets_fields_and_status():
    p = _project(["alpha beta", "gamma delta"])
    words = _words(["alpha", "beta", "gamma", "delta"])
    timings = align_segments([(s.id, s.target_text or "") for s in p.segments], words)
    apply_alignment(p, timings)
    for s in p.segments:
        assert s.target_audio_start_ms is not None
        assert s.target_audio_end_ms is not None
        assert s.target_audio_end_ms > s.target_audio_start_ms
        assert 0.0 <= (s.alignment_confidence or -1) <= 1.0
        assert s.status == SegmentStatus.ALIGNED
    # JSON roundtrip keeps the new fields.
    p2 = DubbingProject.from_dict(p.to_dict())
    assert p2.segments[0].target_audio_start_ms == 0


def test_apply_alignment_rejects_mismatch():
    p = _project(["a b"])
    words = _words(["a", "b"])
    timings = align_segments([("WRONG", "a b")], words)
    with pytest.raises(ValueError, match="mismatch"):
        apply_alignment(p, timings)


def test_confidence_helpers():
    assert conf.confidence(3, 4) == pytest.approx(0.75)
    assert conf.confidence(0, 0) == 0.0
    assert conf.grade(0.95) == "high"
    assert conf.grade(0.7) == "medium"
    assert conf.grade(0.2) == "low"
    assert conf.needs_regeneration(0.2) and not conf.needs_regeneration(0.9)


class _FakeSTT:
    def __init__(self, words):
        self.words = words
        self.calls = 0

    async def transcribe(self, audio_path, *, language=None):
        self.calls += 1
        assert language == "fa"
        return self.words


async def test_transcriber_single_call_and_roundtrip(tmp_path: Path):
    words = _words(["salam", "donya"])
    fake = _FakeSTT(words)
    out = await transcribe_target_audio(tmp_path / "gen.wav", language="fa", provider=fake)
    assert out == words and fake.calls == 1  # one STT request for whole artifact
    path = save_target_transcript(words, tmp_path / "target-transcript.json")
    assert [w.word for w in load_target_transcript(path)] == ["salam", "donya"]


def _tone(path: Path, seconds: float, freq: float = 440.0, rate: int = 16000) -> Path:
    n = int(seconds * rate)
    frames = struct.pack(
        f"<{n}h",
        *[int(8000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)],
    )
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


def test_concat_and_split_roundtrip(tmp_path: Path):
    a = _tone(tmp_path / "chunk-001.wav", 1.0)
    b = _tone(tmp_path / "chunk-002.wav", 2.0)
    combined = segment_audio.concat_wavs([a, b], tmp_path / "combined.wav")
    assert segment_audio.wav_duration_ms(combined) == pytest.approx(3000, abs=5)
    parts = segment_audio.split_wav(combined, [("S0001", 0, 1000), ("S0002", 1000, 3000)], tmp_path / "segs")
    assert segment_audio.wav_duration_ms(parts["S0001"]) == pytest.approx(1000, abs=5)
    assert segment_audio.wav_duration_ms(parts["S0002"]) == pytest.approx(2000, abs=5)


def test_split_all_chunks_maps_global_to_local(tmp_path: Path):
    c1 = _tone(tmp_path / "chunk-001.wav", 1.0)
    c2 = _tone(tmp_path / "chunk-002.wav", 1.0)
    from app.alignment.matcher import SegmentAudioTiming

    timings = {
        "S0001": SegmentAudioTiming("S0001", 0, 1000, 1.0),
        "S0002": SegmentAudioTiming("S0002", 1000, 2000, 1.0),
    }
    out = segment_audio.split_all_chunks([(c1, ["S0001"]), (c2, ["S0002"])], timings, tmp_path / "segs")
    assert set(out) == {"S0001", "S0002"}
    assert all(p.exists() and p.stat().st_size > 44 for p in out.values())


def test_concat_rejects_mixed_params(tmp_path: Path):
    a = _tone(tmp_path / "a.wav", 0.5, rate=16000)
    b = _tone(tmp_path / "b.wav", 0.5, rate=8000)
    with pytest.raises(Exception):
        segment_audio.concat_wavs([a, b], tmp_path / "out.wav")
