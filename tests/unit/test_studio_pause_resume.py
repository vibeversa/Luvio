"""Unit tests for Job pause, resume, and language selection."""

from __future__ import annotations

import json
import threading
import urllib.request
import wave
from pathlib import Path

import pytest

from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication, StudioJobRequest
from app.studio.server import create_server
from app.util.process_manager import (
    CancellationToken,
    JobPausedError,
)


def _write_valid_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)


class TestPauseToken:
    def test_token_pause_lifecycle(self):
        token = CancellationToken()
        assert not token.is_paused()
        assert not token.is_cancelled()

        token.check_cancelled()  # does not raise

        token.pause()
        assert token.is_paused()
        assert not token.is_cancelled()

        with pytest.raises(JobPausedError):
            token.check_cancelled()


class TestStudioPauseResume:
    def test_pause_and_resume_manifest_state(self, tmp_path: Path):
        base_dir = tmp_path / "studio_test"
        base_dir.mkdir(parents=True)
        job_id = "pause_test_job"

        dummy_video = tmp_path / "input.mp4"
        dummy_video.write_bytes(b"\x00" * 1024)

        # 1. Create a job manifest
        job_dir, manifest = v2manifest.create_job(
            base_dir,
            job_id=job_id,
            input_path=dummy_video,
            source_language="auto",
            target_language="fa",
        )
        assert manifest.source_language == "auto"
        assert manifest.target_language == "fa"

        # Create valid dummy artifacts so stage completion validates
        audio_file = job_dir / "source" / "audio.wav"
        _write_valid_wav(audio_file)
        v2manifest.mark_stage_complete(job_dir, "SOURCE_READY", {"audio": "source/audio.wav"})

        words_file = job_dir / "transcript" / "words.json"
        words_file.parent.mkdir(parents=True, exist_ok=True)
        words_file.write_text("[]", encoding="utf-8")
        v2manifest.mark_stage_complete(job_dir, "TRANSCRIBED", {"transcript": "transcript/words.json"})

        with StudioApplication(base_dir=base_dir) as app:
            # 2. Pause the job
            events = []
            app.add_event_listener(lambda jid, d: events.append((jid, d)))

            success = app.pause_job(job_id)
            assert success is True

        manifest_paused = v2manifest.load_manifest(job_dir)
        assert manifest_paused.status == "PAUSED"
        assert manifest_paused.error is None
        assert manifest_paused.failed_stage is None
        assert "SOURCE_READY" in manifest_paused.completed_stages
        assert "TRANSCRIBED" in manifest_paused.completed_stages

        status = app.get_status(job_id)
        assert status["status"] == "PAUSED"
        assert status["source_language"] == "auto"
        assert status["target_language"] == "fa"

        # Check that event was emitted
        paused_events = [e for e in events if e[1].get("status") == "PAUSED"]
        assert len(paused_events) >= 1

    def test_job_request_language_propagation(self, tmp_path: Path):
        base_dir = tmp_path / "lang_test"
        dummy_video = tmp_path / "input.mp4"
        dummy_video.write_bytes(b"\x00" * 1024)

        with StudioApplication(base_dir=base_dir) as app:
            req = StudioJobRequest(
                input_path=dummy_video,
                job_dir=base_dir,
                job_id="lang_prop_job",
                source_language="fr",
                target_language="de",
            )
            assert req.source_language == "fr"
            assert req.target_language == "de"

            d = req.to_dict()
            assert d["source_language"] == "fr"
            assert d["target_language"] == "de"

            base_dir_resolved, job_id, ctx = app._build_context(req)
            assert ctx.source_language == "fr"
            assert ctx.target_language == "de"

    def test_source_language_auto_default(self, tmp_path: Path):
        dummy_video = tmp_path / "input.mp4"
        dummy_video.write_bytes(b"\x00" * 1024)

        req = StudioJobRequest(input_path=dummy_video)
        assert req.source_language == "auto"
        assert req.target_language == "fa"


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


class TestServerPauseAndLanguageEndpoints:
    def test_pause_endpoint(self, studio_server):
        base_url, app, tmp_path = studio_server

        dummy_video = tmp_path / "vid.mp4"
        dummy_video.write_bytes(b"\x00" * 512)

        v2manifest.create_job(
            tmp_path,
            job_id="srv_pause_job",
            input_path=dummy_video,
            source_language="auto",
            target_language="fa",
        )

        req = urllib.request.Request(
            f"{base_url}/api/jobs/srv_pause_job/pause",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data.get("paused") is True
            assert data.get("job_id") == "srv_pause_job"

        status = app.get_status("srv_pause_job")
        assert status["status"] == "PAUSED"

    def test_create_job_with_languages(self, studio_server):
        base_url, app, tmp_path = studio_server

        dummy_video = tmp_path / "vid_lang.mp4"
        dummy_video.write_bytes(b"\x00" * 512)

        def _fake_start(req):
            job_dir, manifest = v2manifest.create_job(
                tmp_path,
                job_id=req.job_id or "job_lang_test",
                input_path=Path(req.input_path),
                source_language=req.source_language,
                target_language=req.target_language,
            )
            return app.get_status(manifest.job_id, tmp_path)

        app.start_job = _fake_start

        payload = {
            "input_path": str(dummy_video),
            "job_id": "job_lang_test",
            "source_language": "es",
            "target_language": "en",
        }
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 202
            data = json.loads(resp.read().decode())
            assert data["status"] == "started"
            job = data["job"]
            assert job["source_language"] == "es"
            assert job["target_language"] == "en"
