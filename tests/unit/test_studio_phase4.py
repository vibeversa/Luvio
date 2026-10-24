"""Unit tests for Phase 4 of Studio UI:
- Chunk-scoped invalidation on segment edit
- Quota impact calculation
- Manual override durable manifest persistence
- Pipeline runner h_aligned respecting manual overrides
- Enriched segment metadata (chunk_id, timing_outcome, alignment_confidence)
- Studio server API endpoints (/impact, /override)
"""

from __future__ import annotations

import json
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.errors import AlignmentQualityError
from app.media.timing import SegmentTiming
from app.orchestration import manifest as v2manifest
from app.orchestration.runner import run_studio_job
from app.studio.application import StudioApplication
from app.tts.chunking import plan_chunks


def _make_valid_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00" * 3200)
    return path


def _create_sample_project(job_dir: Path, job_id: str) -> DubbingProject:
    """Create a project with multiple segments spanning multiple chunks."""
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "translation").mkdir(parents=True, exist_ok=True)
    (job_dir / "tts").mkdir(parents=True, exist_ok=True)
    (job_dir / "mix").mkdir(parents=True, exist_ok=True)
    (job_dir / "alignment" / "segments").mkdir(parents=True, exist_ok=True)

    # 4 segments: s1 & s2 in chunk-001 (total 160s), s3 & s4 in chunk-002 (total 160s)
    segments = [
        DubbingSegment(
            id="s1",
            start_ms=0,
            end_ms=80000,
            source_text="Welcome to the tutorial.",
            target_text="به این آموزش خوش آمدید.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
        ),
        DubbingSegment(
            id="s2",
            start_ms=80000,
            end_ms=160000,
            source_text="We will learn how to build models.",
            target_text="ما یاد خواهیم گرفت که چگونه مدل بسازیم.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
        ),
        DubbingSegment(
            id="s3",
            start_ms=160000,
            end_ms=240000,
            source_text="Next, open your code editor.",
            target_text="سپس ویرایشگر کد خود را باز کنید.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
        ),
        DubbingSegment(
            id="s4",
            start_ms=240000,
            end_ms=320000,
            source_text="Run the startup script.",
            target_text="اسکریپت راه‌اندازی را اجرا کنید.",
            speaker_id="speaker_1",
            status=SegmentStatus.ALIGNED,
        ),
    ]

    project = DubbingProject(
        project_id=job_id,
        source_media=str(job_dir / "source.mp4"),
        segments=segments,
    )
    (job_dir / "project.json").write_text(json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")

    # Create dummy TTS chunk wav and key files
    chunks = plan_chunks(segments)
    for c in chunks:
        wav = job_dir / "tts" / f"{c.chunk_id}.wav"
        key = job_dir / "tts" / f"{c.chunk_id}.key"
        _make_valid_wav(wav)
        key.write_text(f"dummy-hash-key-{c.chunk_id}", encoding="utf-8")

    # Manifest marked completed up to TIMED
    manifest = v2manifest.JobManifest(
        job_id=job_id,
        input_path="source.mp4",
        status="TIMED",
        completed_stages=["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL", "ALIGNED", "TIMED"],
    )
    v2manifest.save_manifest(job_dir, manifest)
    return project


class TestStudioPhase4:
    def test_chunk_impact_calculation(self, tmp_path: Path):
        """get_segment_chunk_impact correctly identifies the covering chunk and quota cost."""
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_impact"
            project = _create_sample_project(job_dir, "job_impact")
            chunks = plan_chunks(project.segments)
            assert len(chunks) >= 2

            impact_s1 = app.get_segment_chunk_impact("job_impact", "s1")
            assert impact_s1["segment_id"] == "s1"
            assert impact_s1["chunk_id"] == chunks[0].chunk_id
            assert impact_s1["segment_count"] == len(chunks[0].segments)
            assert impact_s1["quota_cost"] == 1
            assert (
                "consumes 1 TTS quota call" in impact_s1["warning"]
                or "consume 1 TTS quota call" in impact_s1["warning"]
            )

            impact_s3 = app.get_segment_chunk_impact("job_impact", "s3")
            assert impact_s3["segment_id"] == "s3"
            assert impact_s3["chunk_id"] == chunks[1].chunk_id

    def test_chunk_scoped_invalidation(self, tmp_path: Path):
        """Editing segment s1 deletes ONLY chunk-001's artifacts; chunk-002 remains untouched."""
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_inval"
        project = _create_sample_project(job_dir, "job_inval")
        chunks = plan_chunks(project.segments)
        assert len(chunks) == 2

        c1_wav = job_dir / "tts" / f"{chunks[0].chunk_id}.wav"
        c1_key = job_dir / "tts" / f"{chunks[0].chunk_id}.key"
        c2_wav = job_dir / "tts" / f"{chunks[1].chunk_id}.wav"
        c2_key = job_dir / "tts" / f"{chunks[1].chunk_id}.key"

        assert c1_wav.exists() and c1_key.exists()
        assert c2_wav.exists() and c2_key.exists()

        # Update s1
        ok = app.update_segment_text("job_inval", "s1", "ترجمه جدید و اصلاح‌شده")
        assert ok is True

        # chunk-001 artifacts MUST BE DELETED
        assert not c1_wav.exists()
        assert not c1_key.exists()

        # chunk-002 artifacts MUST REMAIN INTACT
        assert c2_wav.exists()
        assert c2_key.exists()

        # Stages pruned from TTS_PARTIAL onwards
        manifest = v2manifest.load_manifest(job_dir)
        assert "TRANSLATED" in manifest.completed_stages
        assert "TTS_PARTIAL" not in manifest.completed_stages
        assert "ALIGNED" not in manifest.completed_stages
        assert "TIMED" not in manifest.completed_stages

    def test_manual_override_manifest_persistence(self, tmp_path: Path):
        """override_alignment records a durable, visible audit trail in JobManifest."""
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_override"
        _create_sample_project(job_dir, "job_override")

        # Set low confidence in manifest error
        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = "FAILED"
        manifest.failed_stage = "ALIGNED"
        manifest.error = "Low-confidence target alignment for: s2(0.29)"
        v2manifest.save_manifest(job_dir, manifest)

        rec = app.override_alignment("job_override", "s2", reason="Human accepted audition")
        assert rec["stage"] == "ALIGNED"
        assert rec["segment_id"] == "s2"
        assert rec["original_confidence"] == pytest.approx(0.29, 0.01)
        assert rec["approved_by"] == "user"
        assert rec["reason"] == "Human accepted audition"
        assert "approved_at" in rec

        # Check persisted to disk
        disk_manifest = v2manifest.load_manifest(job_dir)
        assert len(disk_manifest.manual_overrides) == 1
        saved = disk_manifest.manual_overrides[0]
        assert saved["segment_id"] == "s2"
        assert saved["stage"] == "ALIGNED"
        assert saved["original_confidence"] == pytest.approx(0.29, 0.01)

    def test_get_segments_enriched(self, tmp_path: Path):
        """get_segments returns chunk_id, alignment_confidence, timing_outcome, and manual_override."""
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_enriched"
        _create_sample_project(job_dir, "job_enriched")

        # Add segment timing file
        timings = [
            SegmentTiming(
                segment_id="s1",
                source_ms=80000,
                target_ms=84000,
                deviation=0.05,
                action="atempo",
                forced_ratio=1.05,
            ).to_dict(),
            SegmentTiming(
                segment_id="s2",
                source_ms=80000,
                target_ms=79000,
                deviation=0.01,
                action="accept",
            ).to_dict(),
        ]
        (job_dir / "mix" / "segment-timing.json").write_text(json.dumps(timings), encoding="utf-8")

        # Set low confidence error & override for s1
        manifest = v2manifest.load_manifest(job_dir)
        manifest.error = "Low-confidence target alignment for: s1(0.32)"
        v2manifest.save_manifest(job_dir, manifest)
        app.override_alignment("job_enriched", "s1", reason="Approved in Studio")

        segments = app.get_segments("job_enriched")
        assert len(segments) == 4

        s1 = next(s for s in segments if s["id"] == "s1")
        assert s1["chunk_id"] == "chunk-001"
        assert s1["chunk_segment_count"] == 2
        assert s1["alignment_confidence"] == pytest.approx(0.32, 0.01)
        assert s1["timing_outcome"] is not None
        assert s1["timing_outcome"]["action"] == "atempo"
        assert s1["timing_outcome"]["ratio"] == 1.05
        assert s1["manual_override"] is not None
        assert s1["manual_override"]["stage"] == "ALIGNED"

        s2 = next(s for s in segments if s["id"] == "s2")
        assert s2["chunk_id"] == "chunk-001"
        assert s2["timing_outcome"] is not None
        assert s2["timing_outcome"]["action"] == "accept"
        assert s2["manual_override"] is None

    @pytest.mark.asyncio
    async def test_h_aligned_bypasses_low_confidence_when_manually_overridden(self, tmp_path: Path):
        """In runner.py, h_aligned raises on low confidence, but skips when manually overridden."""
        base_dir = tmp_path / "jobs"
        job_dir = base_dir / "jobs" / "job_gate"
        project = _create_sample_project(job_dir, "job_gate")
        (job_dir / "source").mkdir(parents=True, exist_ok=True)
        (job_dir / "transcript").mkdir(parents=True, exist_ok=True)
        (job_dir / "source.mp4").write_bytes(b"dummy-mp4")
        _make_valid_wav(job_dir / "source" / "audio.wav")
        (job_dir / "transcript" / "words.json").write_text("[]", encoding="utf-8")

        from app.alignment.matcher import SegmentAudioTiming
        from app.domain.models import DEFAULT_VOICE_PROFILE, WordTimestamp
        from app.orchestration.runner import StudioContext

        mock_words = [WordTimestamp("word", 0, 1000, 0.9)]
        # s1 is 0.35 (below 0.50 threshold!)
        mock_timings = [
            SegmentAudioTiming("s1", 0, 80000, 0.35),
            SegmentAudioTiming("s2", 80000, 160000, 0.85),
            SegmentAudioTiming("s3", 160000, 240000, 0.90),
            SegmentAudioTiming("s4", 240000, 320000, 0.92),
        ]

        class FakeTranscriber:
            async def transcribe(self, *args, **kwargs):
                return mock_words

        class FakeTTS:
            async def synthesize_chunk(self, *args, **kwargs):
                pass

        class FakeTranslator:
            async def translate(self, *args, **kwargs):
                return []

        ctx = StudioContext(
            source_language="en",
            target_language="fa",
            voice=DEFAULT_VOICE_PROFILE,
            tts_strategy="balanced",
            ffmpeg_path=Path("ffmpeg"),
            input_path=job_dir / "source.mp4",
            source_transcriber=FakeTranscriber(),
            translator=FakeTranslator(),
            tts_primary=FakeTTS(),
            target_transcriber=FakeTranscriber(),
        )
        ctx.project = project

        split_dict = {s.id: job_dir / "alignment" / "segments" / f"{s.id}.wav" for s in project.segments}
        for p in split_dict.values():
            _make_valid_wav(p)

        # 1. First test: WITHOUT override, job must fail at ALIGNED stage
        manifest = v2manifest.load_manifest(job_dir)
        manifest.completed_stages = ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"]
        v2manifest.save_manifest(job_dir, manifest)

        with (
            patch("app.alignment.transcriber.transcribe_target_audio", return_value=mock_words),
            patch("app.alignment.matcher.align_segments", return_value=mock_timings),
            patch("app.media.segment_audio.concat_wavs", return_value=job_dir / "combined.wav"),
            patch("app.media.segment_audio.split_all_chunks", return_value=split_dict),
            patch("app.media.mixing.wav_duration_ms", return_value=80000),
            patch(
                "app.media.extract.extract_source_audio",
                return_value=_make_valid_wav(job_dir / "mix" / "background.wav"),
            ),
            patch("app.media.mixing.mix_final", return_value=_make_valid_wav(job_dir / "mix" / "mixed.wav")),
            patch("app.media.render.render_final", return_value=_make_valid_wav(job_dir / "output" / "final.mp4")),
        ):
            with pytest.raises(AlignmentQualityError) as exc_info:
                await run_studio_job(base_dir, "job_gate", ctx)
            assert "s1(0.35)" in str(exc_info.value)

            # 2. Second test: WITH manual override recorded in manifest, job MUST pass ALIGNED stage!
            v2manifest.add_manual_override(
                job_dir=job_dir,
                stage="ALIGNED",
                segment_id="s1",
                original_confidence=0.35,
                reason="User audited audio and confirmed acceptable",
            )

            # Let downstream stages be treated as completed so runner stops after ALIGNED
            manifest = v2manifest.load_manifest(job_dir)
            manifest.completed_stages = [
                "SOURCE_READY",
                "TRANSCRIBED",
                "SEGMENTED",
                "TRANSLATED",
                "TTS_PARTIAL",
                "TIMED",
                "MIXED",
                "RENDERED",
                "COMPLETED",
            ]
            v2manifest.save_manifest(job_dir, manifest)

            await run_studio_job(base_dir, "job_gate", ctx)

            updated = v2manifest.load_manifest(job_dir)
            assert "ALIGNED" in updated.completed_stages
            reloaded_proj = DubbingProject.from_dict(json.loads((job_dir / "project.json").read_text(encoding="utf-8")))
            s1_seg = next(s for s in reloaded_proj.segments if s.id == "s1")
            assert s1_seg.alignment_confidence == pytest.approx(0.35, 0.01)


import threading
import urllib.request

from app.studio.server import create_server


@pytest.fixture
def studio_server(tmp_path: Path):
    app = StudioApplication(base_dir=tmp_path)
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", app, tmp_path

    server.shutdown()
    server.server_close()
    app.close()


class TestStudioServerPhase4:
    def test_api_segment_impact(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_api"
        _create_sample_project(job_dir, "job_api")

        url = f"{base_url}/api/jobs/job_api/segments/s1/impact"
        with urllib.request.urlopen(url) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["segment_id"] == "s1"
            assert data["quota_cost"] == 1
            assert "chunk_id" in data
            assert "warning" in data
            assert "1 TTS quota call" in data["warning"]

    def test_api_segment_override(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_api_ov"
        _create_sample_project(job_dir, "job_api_ov")

        manifest = v2manifest.load_manifest(job_dir)
        manifest.error = "Low-confidence target alignment for: s2(0.28)"
        v2manifest.save_manifest(job_dir, manifest)

        url = f"{base_url}/api/jobs/job_api_ov/segments/s2/override"
        payload = json.dumps({"reason": "Audited in Studio player"}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})

        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["override"]["segment_id"] == "s2"
            assert data["override"]["original_confidence"] == pytest.approx(0.28, 0.01)
            assert data["override"]["reason"] == "Audited in Studio player"

        # Check persisted to manifest
        disk_manifest = v2manifest.load_manifest(job_dir)
        assert len(disk_manifest.manual_overrides) == 1
        assert disk_manifest.manual_overrides[0]["segment_id"] == "s2"

    def test_api_segment_update_returns_impact(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_api_up"
        _create_sample_project(job_dir, "job_api_up")

        url = f"{base_url}/api/jobs/job_api_up/segments/s1"
        payload = json.dumps({"target_text": "متن به روز شده"}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})

        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["updated"] is True
            assert data["segment_id"] == "s1"
            assert "impact" in data
            assert data["impact"]["segment_id"] == "s1"
            assert data["impact"]["quota_cost"] == 1

    def test_resume_auto_overrides_alignment_quality_error(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_resume_ov"
        _create_sample_project(job_dir, "job_resume_ov")

        dummy_video = job_dir / "source.mp4"
        dummy_video.write_bytes(b"\x00" * 1024)

        manifest = v2manifest.load_manifest(job_dir)
        manifest.input_path = str(dummy_video)
        manifest.status = "FAILED"
        manifest.failed_stage = "ALIGNED"
        manifest.completed_stages = ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"]
        manifest.error = "[ALIGNMENT_QUALITY_ERROR] Low-confidence target alignment for: s2(0.28)"
        v2manifest.save_manifest(job_dir, manifest)

        with patch.object(app, "start_job", return_value={"status": "running"}):
            # Call resume endpoint
            url = f"{base_url}/api/jobs/job_resume_ov/resume"
            req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as resp:
                assert resp.status == 202

        # Check persisted manual override in manifest
        disk_manifest = v2manifest.load_manifest(job_dir)
        assert len(disk_manifest.manual_overrides) == 1
        assert disk_manifest.manual_overrides[0]["segment_id"] == "s2"
        assert disk_manifest.manual_overrides[0]["original_confidence"] == pytest.approx(0.28, 0.01)

    def test_api_segment_regenerate(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_api_regen"
        _create_sample_project(job_dir, "job_api_regen")

        # Set up failed stage with manual override and tts chunk file
        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = "FAILED"
        manifest.failed_stage = "ALIGNED"
        manifest.completed_stages = ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"]
        manifest.error = "[ALIGNMENT_QUALITY_ERROR] Low-confidence target alignment for: s1(0.35)"
        manifest.manual_overrides = [{"stage": "ALIGNED", "segment_id": "s1", "approved_by": "user"}]
        v2manifest.save_manifest(job_dir, manifest)

        chunk1_wav = job_dir / "tts" / "chunk-001.wav"
        chunk1_wav.write_bytes(b"wavdata")

        url = f"{base_url}/api/jobs/job_api_regen/segments/s1/regenerate"
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["segment_id"] == "s1"
            assert data["chunk_id"] == "chunk-001"
            assert data["stage_reset_to"] == "TTS_PARTIAL"

        # Check chunk file was deleted and stages pruned
        assert not chunk1_wav.exists()
        reloaded = v2manifest.load_manifest(job_dir)
        assert "TTS_PARTIAL" not in reloaded.completed_stages
        assert reloaded.error is None
        assert reloaded.failed_stage is None
        # Manual override should be removed so it can be re-evaluated
        assert len(reloaded.manual_overrides) == 0
