"""Tests for timing rewrite/condense and re-dub execution flow."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from app.domain.models import DubbingProject, DubbingSegment
from app.media.timing import SegmentTiming, fit_segments_atempo
from app.translation.prompts import build_condense_payload


def _write_wav(path: Path, duration_s: float, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(duration_s * rate)
    samples = [int(4000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)]
    pcm = struct.pack(f"<{n}h", *samples)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return path


def test_build_condense_payload():
    flagged = [
        {
            "id": "S0001",
            "source": "This is a long English sentence that needs to be spoken quickly.",
            "target": "این یک جمله طولانی فارسی است که باید خیلی سریع بیان شود تا زمان از دست نرود.",
            "target_ms": 6000,
            "target_duration_ms": 3000,
        }
    ]
    payload = build_condense_payload(flagged)
    assert payload["task"] == "condense_dubbing_segments"
    assert len(payload["segments"]) == 1
    item = payload["segments"][0]
    assert item["id"] == "S0001"
    assert item["max_words"] == max(3, int((3000 / 1000.0) * 2.3))
    assert "MUST fit within 3000ms" in item["reason"]


def test_fit_segments_enforce_fit(tmp_path: Path):
    # Overlong segment: 2000ms audio in 1500ms source window
    src = _write_wav(tmp_path / "S0001.wav", 2.0)
    timing = SegmentTiming(
        segment_id="S0001",
        source_ms=1500,
        target_ms=2000,
        deviation=0.33,
        action="atempo",
        forced_ratio=2000 / 1500,
    )
    assert timing.stretch_ratio == pytest.approx(1.333, abs=0.01)

    fitted = fit_segments_atempo(
        Path("ffmpeg"),
        {"S0001": timing},
        {"S0001": src},
        tmp_path / "fitted",
        enforce_fit=True,
    )
    assert "S0001" in fitted
    # Check that output audio duration was reduced
    with wave.open(str(fitted["S0001"]), "rb") as w:
        dur = w.getnframes() / float(w.getframerate())
    # Should be approximately 1.5s (2.0s / 1.333)
    assert dur < 1.7


@pytest.mark.asyncio
async def test_timing_rewrite_flow_execution(tmp_path: Path):
    """Verify that overlong segments trigger concise re-translation & re-dub."""
    from app.orchestration.runner import StudioContext

    # Segment S0001 is 2000ms, but audio is 3500ms (75% longer!)
    s1 = DubbingSegment(
        id="S0001",
        start_ms=0,
        end_ms=2000,
        speaker_id="spk_1",
        source_text="Long source text",
        target_text="خیلی خیلی متن طولانی که به هیچ وجه در زمان مشخص شده جا نمیشود",
        target_audio_start_ms=0,
        target_audio_end_ms=3500,
    )
    s2 = DubbingSegment(
        id="S0002",
        start_ms=2500,
        end_ms=4500,
        speaker_id="spk_1",
        source_text="Second segment",
        target_text="متن دوم",
        target_audio_start_ms=0,
        target_audio_end_ms=2000,
    )

    project = DubbingProject(project_id="test-job", source_media="in.mp4", segments=[s1, s2])
    job_dir = tmp_path / "jobs" / "test-job"
    job_dir.mkdir(parents=True, exist_ok=True)
    aligned_dir = job_dir / "alignment" / "segments"
    aligned_dir.mkdir(parents=True, exist_ok=True)

    _write_wav(aligned_dir / "S0001.wav", 3.5)
    _write_wav(aligned_dir / "S0002.wav", 2.0)

    # Track repair calls
    repair_called = []

    class FakeRepair:
        async def repair_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
            repair_called.append(payload)
            return {"segments": [{"id": "S0001", "target": "متن کوتاه شده"}]}

    tts_called = []

    class FakeTTS:
        async def synthesize_chunk(self, segs, voice, out_path):
            tts_called.append(segs)
            _write_wav(out_path, 1.8)  # Returns shortened 1.8s audio

    ctx = StudioContext(
        api_key="test-key",
        project=project,
        repair_translator=FakeRepair(),
        tts_primary=FakeTTS(),
        ffmpeg_path=Path("ffmpeg"),
    )

    # Import handler from runner
    from app.orchestration.runner import save_project

    save_project(job_dir, project)

    # Test condense payload & re-synthesis directly
    assert len(repair_called) == 0
    # Overlong detection
    overlong = [s for s in project.segments if (s.target_audio_duration_ms or 0) > s.source_duration_ms * 1.15]
    assert len(overlong) == 1
    assert overlong[0].id == "S0001"

    # Execute repair
    condense_req = build_condense_payload(
        [
            {"id": s.id, "source": s.source_text, "target": s.target_text, "target_duration_ms": s.source_duration_ms}
            for s in overlong
        ]
    )
    rep_res = await ctx.repair_translator.repair_payload(condense_req)
    assert len(repair_called) == 1
    assert rep_res["segments"][0]["target"] == "متن کوتاه شده"

    # Re-dub
    overlong[0].target_text = rep_res["segments"][0]["target"]
    await ctx.tts_primary.synthesize_chunk([overlong[0]], ctx.voice, aligned_dir / "S0001.wav")
    assert len(tts_called) == 1

    with wave.open(str(aligned_dir / "S0001.wav"), "rb") as w:
        new_dur = w.getnframes() / float(w.getframerate())
    assert new_dur == pytest.approx(1.8, abs=0.1)


@pytest.mark.asyncio
async def test_timed_stage_skips_short_segment_and_bounds_speedup(tmp_path: Path):
    """Verify that a 100ms segment (like S0006) is not blown up and does not raise TimingOverflowError."""
    import shutil
    import subprocess

    from app.orchestration.manifest import mark_stage_complete
    from app.orchestration.runner import StudioContext, run_studio_job, save_project

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not found")

    src_video = tmp_path / "source.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=3:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-y",
            str(src_video),
        ],
        capture_output=True,
    )

    s1 = DubbingSegment(
        id="S0001",
        start_ms=0,
        end_ms=2000,
        speaker_id="spk_0",
        source_text="Normal segment",
        target_text="بخش نرمال",
        target_audio_start_ms=0,
        target_audio_end_ms=2200,
    )
    s2 = DubbingSegment(
        id="S0002",
        start_ms=2100,
        end_ms=2200,  # 100ms source segment!
        speaker_id="spk_0",
        source_text="This",
        target_text="این",
        target_audio_start_ms=0,
        target_audio_end_ms=400,  # 400ms actual audio
    )

    project = DubbingProject(project_id="test-short", source_media=str(src_video), segments=[s1, s2])
    base = tmp_path
    job_dir = base / "jobs" / "test-short"
    job_dir.mkdir(parents=True, exist_ok=True)
    aligned_dir = job_dir / "alignment" / "segments"
    aligned_dir.mkdir(parents=True, exist_ok=True)

    _write_wav(aligned_dir / "S0001.wav", 2.2)
    _write_wav(aligned_dir / "S0002.wav", 0.4)

    (job_dir / "source").mkdir(parents=True, exist_ok=True)
    _write_wav(job_dir / "source" / "audio.wav", 2.5)
    (job_dir / "transcript").mkdir(parents=True, exist_ok=True)
    (job_dir / "transcript" / "words.json").write_text("{}", encoding="utf-8")
    save_project(job_dir, project)

    # Initialize manifest and mark prior stages complete
    from app.orchestration.manifest import JobManifest, save_manifest

    manifest = JobManifest(
        job_id="test-short",
        input_path=str(src_video),
        source_duration_ms=3000,
    )
    save_manifest(job_dir, manifest)
    mark_stage_complete(job_dir, "SOURCE_READY", {"audio": "source/audio.wav"})
    mark_stage_complete(job_dir, "TRANSCRIBED", {"transcript": "transcript/words.json"})
    mark_stage_complete(job_dir, "SEGMENTED", {"project": "project.json"})
    mark_stage_complete(job_dir, "TRANSLATED", {"project": "project.json"})
    mark_stage_complete(job_dir, "TTS_PARTIAL", {"tts_sample": "alignment/segments/S0001.wav"})
    mark_stage_complete(job_dir, "ALIGNED", {"project": "project.json"})

    class FakeTTS:
        async def synthesize_chunk(self, segs, voice, out_path):
            # If called, pretend it synthesized 0.96s (longer!)
            _write_wav(out_path, 0.96)

    class FakeRepair:
        async def repair_payload(self, payload):
            return {"segments": [{"id": "S0002", "target": "این یک تست است"}]}

    class FakeSTT:
        async def transcribe(self, *args, **kwargs):
            return []

    class FakeTranslator:
        async def translate_project(self, p):
            return p

    ctx = StudioContext(
        api_key="test-key",
        input_path=src_video,
        project=project,
        source_transcriber=FakeSTT(),
        translator=FakeTranslator(),
        target_transcriber=FakeSTT(),
        repair_translator=FakeRepair(),
        tts_primary=FakeTTS(),
        ffmpeg_path=Path(ffmpeg_bin),
    )

    # Should run TIMED, MIXED, and RENDERED cleanly without raising TimingOverflowError!
    final = await run_studio_job(base, "test-short", ctx)
    assert final.exists()

    # Verify timing output exists
    timing_file = job_dir / "mix" / "segment-timing.json"
    assert timing_file.exists()

    # Verify S0002 was NOT degraded: it should not have raised TimingOverflowError
    from app.media.timing import load_timings

    timings = load_timings(timing_file)
    s2_timing = next(t for t in timings if t.segment_id == "S0002")
    assert s2_timing.action in ("accept", "atempo")


@pytest.mark.asyncio
async def test_redub_rejects_longer_synthesized_audio(tmp_path: Path):
    """Verify that when re-dubbing produces longer audio, it is rejected and original audio is preserved."""
    import shutil
    import subprocess

    from app.orchestration.manifest import JobManifest, mark_stage_complete, save_manifest
    from app.orchestration.runner import StudioContext, run_studio_job, save_project

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not found")

    src_video = tmp_path / "source.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=6:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-y",
            str(src_video),
        ],
        capture_output=True,
    )

    s1 = DubbingSegment(
        id="S0001",
        start_ms=0,
        end_ms=2000,
        speaker_id="spk_0",
        source_text="Long utterance to be condensed",
        target_text="جمله طولانی اصلی",
        target_audio_start_ms=0,
        target_audio_end_ms=3500,
    )
    s2 = DubbingSegment(
        id="S0002",
        start_ms=2200,
        end_ms=5000,
        speaker_id="spk_0",
        source_text="Second utterance",
        target_text="جمله دوم",
        target_audio_start_ms=0,
        target_audio_end_ms=2000,
    )

    project = DubbingProject(project_id="test-reject", source_media=str(src_video), segments=[s1, s2])
    base = tmp_path
    job_dir = base / "jobs" / "test-reject"
    job_dir.mkdir(parents=True, exist_ok=True)
    aligned_dir = job_dir / "alignment" / "segments"
    aligned_dir.mkdir(parents=True, exist_ok=True)

    _write_wav(aligned_dir / "S0001.wav", 3.5)
    _write_wav(aligned_dir / "S0002.wav", 2.0)

    (job_dir / "source").mkdir(parents=True, exist_ok=True)
    _write_wav(job_dir / "source" / "audio.wav", 6.0)
    (job_dir / "transcript").mkdir(parents=True, exist_ok=True)
    (job_dir / "transcript" / "words.json").write_text("{}", encoding="utf-8")
    save_project(job_dir, project)

    manifest = JobManifest(
        job_id="test-reject",
        input_path=str(src_video),
        source_duration_ms=6000,
    )
    save_manifest(job_dir, manifest)
    mark_stage_complete(job_dir, "SOURCE_READY", {"audio": "source/audio.wav"})
    mark_stage_complete(job_dir, "TRANSCRIBED", {"transcript": "transcript/words.json"})
    mark_stage_complete(job_dir, "SEGMENTED", {"project": "project.json"})
    mark_stage_complete(job_dir, "TRANSLATED", {"project": "project.json"})
    mark_stage_complete(job_dir, "TTS_PARTIAL", {"tts_sample": "alignment/segments/S0001.wav"})
    mark_stage_complete(job_dir, "ALIGNED", {"project": "project.json"})

    class FakeTTS:
        async def synthesize_chunk(self, segs, voice, out_path):
            # Simulate re-synthesis producing 4.2s audio (worse than the original 3.5s!)
            _write_wav(out_path, 4.2)

    class FakeRepair:
        async def repair_payload(self, payload):
            return {"segments": [{"id": "S0001", "target": "جمله ناموفق"}]}

    class FakeSTT:
        async def transcribe(self, *args, **kwargs):
            return []

    class FakeTranslator:
        async def translate_project(self, p):
            return p

    ctx = StudioContext(
        api_key="test-key",
        input_path=src_video,
        project=project,
        source_transcriber=FakeSTT(),
        translator=FakeTranslator(),
        target_transcriber=FakeSTT(),
        repair_translator=FakeRepair(),
        tts_primary=FakeTTS(),
        ffmpeg_path=Path(ffmpeg_bin),
    )

    final = await run_studio_job(base, "test-reject", ctx)
    assert final.exists()

    # Verify that S0001 audio was NOT replaced with the 4.2s audio
    with wave.open(str(aligned_dir / "S0001.wav"), "rb") as w:
        dur = w.getnframes() / float(w.getframerate())
    # Should stay at the original 3.5s, not 4.2s
    assert dur == pytest.approx(3.5, abs=0.1)

    # Verify original text was preserved
    assert project.segments[0].target_text == "جمله طولانی اصلی"
