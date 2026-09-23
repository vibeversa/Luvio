import json
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from app.domain.enums import PipelineState
from app.domain.models import DubbingProject, DubbingSegment
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication, StudioJobRequest


class TestStudioApplication:
    def test_list_jobs_empty(self, tmp_path):
        app = StudioApplication(base_dir=tmp_path)
        assert app.list_jobs() == []

    def test_get_status_defensive_verification(self, tmp_path):
        app = StudioApplication(base_dir=tmp_path)
        job_dir = tmp_path / "jobs" / "job_test"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "output").mkdir(parents=True, exist_ok=True)

        # Create valid manifest
        manifest = v2manifest.JobManifest(
            job_id="job_test",
            input_path="test.mp4",
            status="COMPLETED",
            completed_stages=["SOURCE_READY", "COMPLETED"],
            artifacts={"final": "output/final.mp4", "missing": "missing.wav"},
            stage_artifacts={"SOURCE_READY": {"audio": "source/audio.wav"}},
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Before final.mp4 exists, COMPLETED stage is not verified
        status = app.get_status("job_test")
        assert "COMPLETED" not in status["completed_stages"]
        assert "final" not in status["artifacts"]

        # Now create final.mp4
        final_file = job_dir / "output" / "final.mp4"
        final_file.write_bytes(b"dummy-mp4-data")

        status_after = app.get_status("job_test")
        assert "COMPLETED" in status_after["completed_stages"]
        assert status_after["artifacts"].get("final") == "output/final.mp4"
        # missing artifact should not be in verified artifacts
        assert "missing" not in status_after["artifacts"]

    def test_update_segment_text(self, tmp_path):
        app = StudioApplication(base_dir=tmp_path)
        job_dir = tmp_path / "jobs" / "job_edit"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "translation").mkdir(parents=True, exist_ok=True)

        manifest = v2manifest.JobManifest(job_id="job_edit", input_path="test.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        project = DubbingProject(
            project_id="job_edit",
            source_media="test.mp4",
            segments=[
                DubbingSegment(id="s1", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="Hello", target_text="سلام"),
                DubbingSegment(id="s2", start_ms=1000, end_ms=2000, speaker_id="spk_1", source_text="World", target_text="جهان"),
            ],
        )
        (job_dir / "project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")
        (job_dir / "translation" / "translation.json").write_text(
            json.dumps({"segments": [{"id": "s1", "target": "سلام"}]}), encoding="utf-8"
        )

        ok = app.update_segment_text("job_edit", "s1", "درود")
        assert ok is True

        updated_project = json.loads((job_dir / "project.json").read_text(encoding="utf-8"))
        assert updated_project["segments"][0]["target_text"] == "درود"

        updated_tr = json.loads((job_dir / "translation" / "translation.json").read_text(encoding="utf-8"))
        assert updated_tr["segments"][0]["target"] == "درود"

    def test_inspect_media_quota_warning(self, tmp_path):
        app = StudioApplication(base_dir=tmp_path)
        dummy_video = tmp_path / "video.mp4"
        dummy_video.write_bytes(b"dummy")

        mock_info = MagicMock()
        mock_info.duration_seconds = 2000.0  # Long video requiring multiple chunks
        mock_info.has_video = True
        mock_info.has_audio = True
        mock_info.video_codec = "h264"
        mock_info.audio_codec = "aac"

        with patch("app.studio.application.probe_media", return_value=mock_info):
            inspection = app.inspect_media(dummy_video)
            assert inspection["duration_seconds"] == 2000.0
            assert inspection["has_video"] is True
            # Over 8 chunks (165s each -> ~13 chunks) will exceed daily allowance of 8
            assert inspection["quota_plan"]["fallback_tts_chunks"] > 0
            assert inspection["quota_plan"]["warning"] is not None
            assert "gemini-3.8-live" in inspection["quota_plan"]["warning"]
