"""Unit tests for the 3 pipeline modes, 6 directed transitions, validator, and guards."""

from __future__ import annotations

import wave
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import PipelineMode, PipelineState
from app.errors import ConfigurationError
from app.orchestration import manifest as v2manifest
from app.orchestration.rerun import plan_rerun
from app.orchestration.validator import validate_job_dir
from app.tts.service import TTSService


def _write_wav(path: Path, *, duration_s: float = 0.2, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = max(1, int(duration_s * rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * nframes)
    return path


class _FakeChunkSynth:
    def __init__(self, model: str) -> None:
        self.model = model
        self.model_used = model
        self.requests_made = 0

    async def synthesize_chunk(self, segments: list[Any], voice: Any, out_path: Path) -> Path:
        self.requests_made += 1
        return _write_wav(out_path)


class TestDirectedModeTransitions:
    @pytest.mark.parametrize(
        ("src", "dst", "expected_stage"),
        [
            ("regular", "live_segmented", PipelineState.TTS_PARTIAL.value),
            ("live_segmented", "regular", PipelineState.TTS_PARTIAL.value),
            ("regular", "live_translate", PipelineState.TRANSCRIBED.value),
            ("live_segmented", "live_translate", PipelineState.TRANSCRIBED.value),
            ("live_translate", "regular", PipelineState.TRANSCRIBED.value),
            ("live_translate", "live_segmented", PipelineState.TRANSCRIBED.value),
        ],
    )
    def test_all_six_mode_transitions(self, src: str, dst: str, expected_stage: str) -> None:
        plan = plan_rerun(
            {"pipeline_mode": src, "target_language": "fa", "voice": "fa-narrator-01"},
            {"pipeline_mode": dst},
        )
        assert plan.stage == expected_stage
        assert plan.merged["pipeline_mode"] == dst

    def test_ignored_params_reported_for_live_translate(self) -> None:
        plan = plan_rerun(
            {"pipeline_mode": "regular", "target_language": "fa"},
            {
                "pipeline_mode": "live_translate",
                "tts_strategy": "quality",
                "repair_model": "gemini-3.5-flash-lite",
                "translation_model": "gemini-helium",
            },
        )
        assert set(plan.ignored_params) >= {"tts_strategy", "repair_model", "translation_model"}
        assert plan.merged["pipeline_mode"] == "live_translate"

    def test_ignored_params_reported_for_segmented_modes(self) -> None:
        plan = plan_rerun(
            {"pipeline_mode": "live_translate", "target_language": "fa"},
            {"pipeline_mode": "regular", "gemini_model": "gemini-4-live-translate"},
        )
        assert "gemini_model" in plan.ignored_params


class TestForceLiveTTSGuard:
    def test_regular_throughput_still_requires_benchmark(self) -> None:
        primary = _FakeChunkSynth("gemini-3.8-flash-tts")
        overflow = _FakeChunkSynth("gemini-4-live")
        svc = TTSService(primary, overflow, strategy="throughput", live_benchmark_passed=False)
        with pytest.raises(ConfigurationError, match="benchmark"):
            svc._route(2, 60.0, None)

    def test_force_live_tts_routes_without_flipping_benchmark(self) -> None:
        primary = _FakeChunkSynth("gemini-3.8-flash-tts")
        overflow = _FakeChunkSynth("gemini-4-live")
        svc = TTSService(
            primary,
            overflow,
            strategy="balanced",
            live_benchmark_passed=False,
            force_live_tts=True,
        )
        assert svc.live_benchmark_passed is False
        assert svc._route(3, 60.0, None) == ["overflow", "overflow", "overflow"]


class TestLiveTranslateManifestAndValidator:
    def test_validator_accepts_live_translate_skipped_stages_without_stubs(self, tmp_path: Path) -> None:
        input_file = tmp_path / "in.mp4"
        input_file.write_bytes(b"video")
        output_file = tmp_path / "out.mp4"
        output_file.write_bytes(b"dubbed")

        job_dir, manifest = v2manifest.create_job(
            tmp_path,
            job_id="lt-job",
            input_path=input_file,
            output_path=output_file,
        )
        live_wav = _write_wav(job_dir / "tts" / "live-translated.wav")
        manifest.params = {"pipeline_mode": PipelineMode.LIVE_TRANSLATE.value}
        manifest.completed_stages = ["SOURCE_READY", "MIXED", "RENDERED", "COMPLETED"]
        manifest.skipped_stages = [
            "TRANSCRIBED",
            "SEGMENTED",
            "TRANSLATED",
            "TTS_PARTIAL",
            "ALIGNED",
            "TIMED",
        ]
        manifest.artifacts = {
            "live_translated_audio": str(live_wav.relative_to(job_dir)),
        }
        manifest.status = PipelineState.COMPLETED.value
        v2manifest.save_manifest(job_dir, manifest)

        assert not (job_dir / "transcript" / "words.json").exists()
        assert not (job_dir / "mix" / "segment-timing.json").exists()

        report = validate_job_dir(job_dir)
        assert report.ok is True, report.to_dict()

    def test_validator_rejects_overlap_between_completed_and_skipped(self, tmp_path: Path) -> None:
        input_file = tmp_path / "in.mp4"
        input_file.write_bytes(b"video")
        job_dir, manifest = v2manifest.create_job(tmp_path, job_id="bad-lt", input_path=input_file)
        manifest.completed_stages = ["SOURCE_READY", "TRANSCRIBED"]
        manifest.skipped_stages = ["TRANSCRIBED"]
        v2manifest.save_manifest(job_dir, manifest)

        report = validate_job_dir(job_dir)
        assert report.ok is False
        by_name = {c.name: c for c in report.checks}
        assert by_name["skipped_stages_valid"].ok is False

    def test_legacy_manifest_without_skipped_or_mode_meta_defaults_safely(self) -> None:
        m = v2manifest.JobManifest.from_dict({"job_id": "legacy-1"})
        assert m.skipped_stages == []
        assert m.mode_meta == {}
        assert m.params == {}
