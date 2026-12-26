"""Phase 7 tests: quota-aware TTS fallback routing (fakes only, no API)."""

from __future__ import annotations

import wave
from pathlib import Path

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment, VoiceProfile
from app.errors import ConfigurationError, QuotaExceededError
from app.orchestration.model_catalog import DEFAULT_BATCH_TTS_MODEL, DEFAULT_LIVE_TTS_MODEL
from app.tts.service import TTSService, chunk_filename, tts_cache_key

TTS_MODEL = DEFAULT_BATCH_TTS_MODEL
LIVE_MODEL = DEFAULT_LIVE_TTS_MODEL

VOICE = VoiceProfile(
    id="fa-narrator-01",
    model=TTS_MODEL,
    voice_name="Kore",
    audio_profile="profile",
    scene="scene",
    director_notes="notes",
)


def _project(num: int, seg_s: float = 15.0) -> DubbingProject:
    segs = [
        DubbingSegment(
            id=f"S{i + 1:04d}",
            start_ms=int(i * seg_s * 1000),
            end_ms=int(i * seg_s * 1000 + (seg_s * 1000 - 200)),
            speaker_id="spk_1",
            source_text=f"source {i}",
            target_text=f"target {i}",
            status=SegmentStatus.TRANSLATED,
        )
        for i in range(num)
    ]
    return DubbingProject(project_id="p1", source_media="in.mp4", segments=segs)


class FakeSynth:
    def __init__(self, model: str):
        self.model = model
        self.requests_made = 0
        self.calls: list[list[str]] = []

    async def synthesize_chunk(self, segments, voice, out_path):
        self.calls.append([s.id for s in segments])
        self.requests_made += 1
        # One call per chunk, never per segment.
        assert len(segments) > 1
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x00\x00" * 480)
        return out_path


def test_chunk_filenames():
    assert chunk_filename("chunk-001") == "chunk-001.wav"


def test_cache_key_changes_with_translation():
    k1 = tts_cache_key(["a"], VOICE)
    assert k1 == tts_cache_key(["a"], VOICE)
    assert k1 != tts_cache_key(["b"], VOICE)
    assert k1 != tts_cache_key(["a"], VOICE, model=LIVE_MODEL)


async def test_quality_routes_all_primary(tmp_path: Path):
    p = _project(22)  # ~330s -> 2 chunks
    primary, overflow = FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL)
    svc = TTSService(primary, overflow, strategy="quality")
    run = await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert [x.name for x in run.paths] == ["chunk-001.wav", "chunk-002.wav"]
    assert primary.requests_made == 2 and overflow.requests_made == 0
    assert svc.primary_requests == 2 and svc.overflow_requests == 0
    assert all(s.status == SegmentStatus.SYNTHESIZED for s in p.segments)


async def test_quality_raises_over_budget():
    p = _project(100)  # 1500s -> ~10 chunks, budget allows 8
    svc = TTSService(FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL), strategy="quality")
    with pytest.raises(QuotaExceededError, match="balanced"):
        await svc.synthesize_project(p, VOICE, Path("unused") / "tts")


async def test_balanced_overflows_beyond_budget(tmp_path: Path):
    p = _project(100)  # ~10 chunks: 8 primary + 2 overflow
    primary, overflow = FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL)
    svc = TTSService(primary, overflow, strategy="balanced")
    run = await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert primary.requests_made == 8
    assert overflow.requests_made == len(run.paths) - 8 > 0
    assert svc.primary_requests == 8
    # No per-segment calls: every call carried a multi-segment chunk.
    assert sum(len(c) for c in primary.calls + overflow.calls) == 100


async def test_balanced_remaining_quota_respected(tmp_path: Path):
    p = _project(22)  # 2 chunks by duration estimate
    primary, overflow = FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL)
    svc = TTSService(primary, overflow, strategy="balanced")
    await svc.synthesize_project(p, VOICE, tmp_path / "tts", remaining={TTS_MODEL: 3})  # 3 left - 2 reserve = 1 primary
    assert primary.requests_made == 1 and overflow.requests_made == 1


async def test_balanced_needs_overflow_provider():
    p = _project(100)
    svc = TTSService(FakeSynth(TTS_MODEL), None, strategy="balanced")
    with pytest.raises(ConfigurationError, match="overflow provider"):
        await svc.synthesize_project(p, VOICE, Path("unused") / "tts")


async def test_throughput_gated_by_benchmark():
    p = _project(22)
    svc = TTSService(FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL), strategy="throughput")
    with pytest.raises(ConfigurationError, match="benchmark"):
        await svc.synthesize_project(p, VOICE, Path("unused") / "tts")


async def test_throughput_all_overflow_after_benchmark(tmp_path: Path):
    p = _project(22)
    primary, overflow = FakeSynth(TTS_MODEL), FakeSynth(LIVE_MODEL)
    svc = TTSService(primary, overflow, strategy="throughput", live_benchmark_passed=True)
    await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert primary.requests_made == 0 and overflow.requests_made == 2


async def test_cache_reuse_and_invalidation(tmp_path: Path):
    p = _project(22)
    primary = FakeSynth(TTS_MODEL)
    svc = TTSService(primary, None, strategy="quality")
    await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert primary.requests_made == 2
    await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert primary.requests_made == 2  # cache hit, no new calls
    p.segments[0].target_text = "CHANGED"
    await svc.synthesize_project(p, VOICE, tmp_path / "tts")
    assert primary.requests_made == 3  # only the changed chunk regenerated


async def test_missing_translation_rejected(tmp_path: Path):
    p = _project(22)
    p.segments[5].target_text = None
    svc = TTSService(FakeSynth(TTS_MODEL), None, strategy="quality")
    with pytest.raises(Exception, match="translate first"):
        await svc.synthesize_project(p, VOICE, tmp_path / "tts")


async def test_unknown_strategy_rejected():
    with pytest.raises(ConfigurationError, match="unknown TTS strategy"):
        TTSService(FakeSynth(TTS_MODEL), strategy="turbo")


async def test_sidecar_key_reflects_actual_model_used(tmp_path: Path):
    class SwitchingSynth(FakeSynth):
        async def synthesize_chunk(self, segments, voice, out_path):
            self.model_used = "gemini-2.5-flash-preview-tts"
            self.model = "gemini-2.5-flash-preview-tts"
            return await super().synthesize_chunk(segments, voice, out_path)

    p = _project(22)
    primary = SwitchingSynth(TTS_MODEL)
    svc = TTSService(primary, None, strategy="quality")
    tts_dir = tmp_path / "tts"
    await svc.synthesize_project(p, VOICE, tts_dir)
    sidecar = tts_dir / "chunk-001.key"
    first_chunk_segs = [s.target_text or "" for s in p.segments if s.id in primary.calls[0]]
    expected_key = tts_cache_key(first_chunk_segs, VOICE, model="gemini-2.5-flash-preview-tts")
    assert sidecar.read_text(encoding="utf-8").strip() == expected_key
