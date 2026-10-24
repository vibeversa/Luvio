import json
from unittest.mock import MagicMock, patch

from app.domain.models import DubbingProject, DubbingSegment
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication


class TestStudioApplication:
    def test_studio_application_cleans_up_stage_listener(self, tmp_path):
        initial_count = len(v2manifest._stage_listeners)
        with StudioApplication(base_dir=tmp_path):
            assert len(v2manifest._stage_listeners) == initial_count + 1
        assert len(v2manifest._stage_listeners) == initial_count

        app2 = StudioApplication(base_dir=tmp_path)
        assert len(v2manifest._stage_listeners) == initial_count + 1
        app2.close()
        assert len(v2manifest._stage_listeners) == initial_count

    def test_list_jobs_empty(self, tmp_path):
        with StudioApplication(base_dir=tmp_path) as app:
            assert app.list_jobs() == []

    def test_get_status_defensive_verification(self, tmp_path):
        with StudioApplication(base_dir=tmp_path) as app:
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
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_edit"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "translation").mkdir(parents=True, exist_ok=True)

        manifest = v2manifest.JobManifest(job_id="job_edit", input_path="test.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        project = DubbingProject(
            project_id="job_edit",
            source_media="test.mp4",
            segments=[
                DubbingSegment(
                    id="s1", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="Hello", target_text="سلام"
                ),
                DubbingSegment(
                    id="s2", start_ms=1000, end_ms=2000, speaker_id="spk_1", source_text="World", target_text="جهان"
                ),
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
        with StudioApplication(base_dir=tmp_path) as app:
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

    def test_partial_tts_chunks_not_verified(self, tmp_path):
        import wave

        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "partial_tts_job"
        job_dir.mkdir(parents=True, exist_ok=True)
        tts_dir = job_dir / "tts"
        tts_dir.mkdir(parents=True, exist_ok=True)

        # 3 segments spanning across chunks
        project = DubbingProject(
            project_id="partial_tts_job",
            source_media="test.mp4",
            segments=[
                DubbingSegment(
                    id="s1", start_ms=0, end_ms=100000, speaker_id="spk_1", source_text="Hello", target_text="سلام"
                ),
                DubbingSegment(
                    id="s2", start_ms=100000, end_ms=200000, speaker_id="spk_1", source_text="World", target_text="جهان"
                ),
                DubbingSegment(
                    id="s3", start_ms=200000, end_ms=350000, speaker_id="spk_1", source_text="Third", target_text="سوم"
                ),
            ],
        )
        (job_dir / "project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")

        # Manifest claims TTS_PARTIAL is complete
        manifest = v2manifest.JobManifest(
            job_id="partial_tts_job",
            input_path="test.mp4",
            status="TTS_PARTIAL",
            completed_stages=["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"],
            stage_artifacts={
                "tts:chunk-001": "tts/chunk-001.wav",
                "tts:chunk-002": "tts/chunk-002.wav",
            },
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Only create chunk 1, leave chunk 2 missing (genuinely partial TTS run)
        c1 = tts_dir / "chunk-001.wav"
        with wave.open(str(c1), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 1600)

        # Must NOT be considered complete!
        assert v2manifest.is_stage_complete(job_dir, "TTS_PARTIAL") is False

        # StudioApplication get_status defensively rejects false-green
        status = app.get_status("partial_tts_job")
        assert "TTS_PARTIAL" not in status["completed_stages"]

        # Now create chunk 2 as a valid WAV
        c2 = tts_dir / "chunk-002.wav"
        with wave.open(str(c2), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 1600)

        # Now that all chunks exist, it verifies
        assert v2manifest.is_stage_complete(job_dir, "TTS_PARTIAL") is True
        status_now = app.get_status("partial_tts_job")
        assert "TTS_PARTIAL" in status_now["completed_stages"]

    def test_update_segment_text_prunes_downstream_stages(self, tmp_path):
        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "prune_test"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "translation").mkdir(parents=True, exist_ok=True)

        manifest = v2manifest.JobManifest(
            job_id="prune_test",
            input_path="test.mp4",
            status="ALIGNED",
            completed_stages=["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL", "ALIGNED"],
        )
        v2manifest.save_manifest(job_dir, manifest)

        project = DubbingProject(
            project_id="prune_test",
            source_media="test.mp4",
            segments=[
                DubbingSegment(
                    id="s1", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="Hello", target_text="سلام"
                ),
            ],
        )
        (job_dir / "project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")

        # Edit text on segment
        app.update_segment_text("prune_test", "s1", "سلام جدید")

        # Verify that TTS_PARTIAL and ALIGNED were pruned from completed_stages
        m_after = v2manifest.load_manifest(job_dir)
        assert "TTS_PARTIAL" not in m_after.completed_stages
        assert "ALIGNED" not in m_after.completed_stages
        assert "TRANSLATED" in m_after.completed_stages
        assert "SEGMENTED" in m_after.completed_stages

    def test_fallback_distinguishes_stages_sharing_project_json(self, tmp_path):
        """Verify fallback check doesn't blindly pass on project.json existence without stage data."""
        job_dir = tmp_path / "jobs" / "semantic_fallback_test"
        job_dir.mkdir(parents=True, exist_ok=True)

        # 1. SEGMENTED project (no target_text, no audio/timing)
        project = DubbingProject(
            project_id="semantic_fallback_test",
            source_media="test.mp4",
            segments=[
                DubbingSegment(
                    id="s1", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="Hello", target_text=""
                ),
            ],
        )
        (job_dir / "project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")

        # Manifest with missing stage_artifacts but claiming later stages
        manifest = v2manifest.JobManifest(
            job_id="semantic_fallback_test",
            input_path="test.mp4",
            status="TIMED",
            completed_stages=["SEGMENTED", "TRANSLATED", "ALIGNED", "TIMED"],
            stage_artifacts={},  # Force fallback path
        )
        v2manifest.save_manifest(job_dir, manifest)

        # SEGMENTED is valid
        assert v2manifest.is_stage_complete(job_dir, "SEGMENTED") is True
        # TRANSLATED must be False because target_text is empty
        assert v2manifest.is_stage_complete(job_dir, "TRANSLATED") is False
        # ALIGNED and TIMED must also be False
        assert v2manifest.is_stage_complete(job_dir, "ALIGNED") is False
        assert v2manifest.is_stage_complete(job_dir, "TIMED") is False

        # 2. Populate target_text (now TRANSLATED has data)
        project.segments[0].target_text = "سلام"
        (job_dir / "project.json").write_text(json.dumps(project.to_dict()), encoding="utf-8")
        assert v2manifest.is_stage_complete(job_dir, "TRANSLATED") is True
        assert v2manifest.is_stage_complete(job_dir, "ALIGNED") is False

        # 3. Add alignment sidecar
        (job_dir / "alignment").mkdir(parents=True, exist_ok=True)
        (job_dir / "alignment" / "target-transcript.json").write_text("{}", encoding="utf-8")
        assert v2manifest.is_stage_complete(job_dir, "ALIGNED") is True
        assert v2manifest.is_stage_complete(job_dir, "TIMED") is False

        # 4. Add timing sidecar
        (job_dir / "mix").mkdir(parents=True, exist_ok=True)
        (job_dir / "mix" / "segment-timing.json").write_text("[]", encoding="utf-8")
        assert v2manifest.is_stage_complete(job_dir, "TIMED") is True

    def test_delete_job_success(self, tmp_path):
        with StudioApplication(base_dir=tmp_path) as app:
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir(parents=True, exist_ok=True)
            source_video = uploads_dir / "my_video.mp4"
            source_video.write_bytes(b"source_mp4_bytes")
            target_video = uploads_dir / "my_video_dubbed.mp4"
            target_video.write_bytes(b"dubbed_mp4_bytes")

            job_dir = tmp_path / "jobs" / "job_delete_test"
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "output").mkdir(parents=True, exist_ok=True)
            (job_dir / "output" / "final.mp4").write_bytes(b"final_mp4_bytes")
            (job_dir / "source").mkdir(parents=True, exist_ok=True)
            (job_dir / "source" / "audio.wav").write_bytes(b"audio_bytes")

            manifest = v2manifest.JobManifest(
                job_id="job_delete_test",
                input_path=str(source_video),
                output_path=str(target_video),
                status="COMPLETED",
                artifacts={"final": "output/final.mp4", "audio": "source/audio.wav"},
            )
            v2manifest.save_manifest(job_dir, manifest)

            # Pre-condition: files exist and job is listed
            assert source_video.exists()
            assert target_video.exists()
            assert job_dir.exists()
            assert len(app.list_jobs()) == 1

            # Delete the job
            result = app.delete_job("job_delete_test")

            # Post-condition: everything is deleted
            assert not job_dir.exists()
            assert not source_video.exists()
            assert not target_video.exists()
            assert len(app.list_jobs()) == 0
            assert result["job_id"] == "job_delete_test"
            assert str(source_video) in result["deleted_files"]
            assert str(target_video) in result["deleted_files"]
            assert str(job_dir) in result["deleted_dirs"]

    def test_delete_job_not_found(self, tmp_path):
        import pytest

        with StudioApplication(base_dir=tmp_path) as app:
            with pytest.raises(FileNotFoundError):
                app.delete_job("non_existent_job_123")

    def test_delete_job_path_traversal(self, tmp_path):
        import pytest

        with StudioApplication(base_dir=tmp_path) as app:
            with pytest.raises(ValueError):
                app.delete_job("../../etc/passwd")

    def test_delete_job_cancels_running_task(self, tmp_path):
        from unittest.mock import MagicMock

        with StudioApplication(base_dir=tmp_path) as app:
            job_dir = tmp_path / "jobs" / "job_running"
            job_dir.mkdir(parents=True, exist_ok=True)
            manifest = v2manifest.JobManifest(
                job_id="job_running",
                input_path="running.mp4",
                status="SOURCE_READY",
            )
            v2manifest.save_manifest(job_dir, manifest)

            mock_task = MagicMock()
            app._active_tasks["job_running"] = mock_task

            app.delete_job("job_running")
            assert mock_task.cancel.called
            assert not job_dir.exists()
            assert "job_running" not in app._active_tasks
