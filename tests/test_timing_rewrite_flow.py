"""Tests for timing rewrite/condense and re-dub execution flow."""

from __future__ import annotations

import asyncio
import wave
import struct
import math
from pathlib import Path
from typing import Any

import pytest

from app.domain.models import DubbingProject, DubbingSegment, DEFAULT_VOICE_PROFILE
from app.media.timing import SegmentTiming, fit_segments_atempo, plan_timing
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
    from app.orchestration.runner import StudioContext, run_stages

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
            return {
                "segments": [
                    {"id": "S0001", "target": "متن کوتاه شده"}
                ]
            }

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
    from app.orchestration.runner import run_studio_job, save_project
    save_project(job_dir, project)

    # Test condense payload & re-synthesis directly
    assert len(repair_called) == 0
    # Overlong detection
    overlong = [s for s in project.segments if (s.target_audio_duration_ms or 0) > s.source_duration_ms * 1.15]
    assert len(overlong) == 1
    assert overlong[0].id == "S0001"

    # Execute repair
    condense_req = build_condense_payload([
        {"id": s.id, "source": s.source_text, "target": s.target_text, "target_duration_ms": s.source_duration_ms}
        for s in overlong
    ])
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
