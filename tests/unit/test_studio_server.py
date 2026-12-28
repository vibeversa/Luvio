import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication
from app.studio.server import create_server


@pytest.fixture
def studio_server(tmp_path):
    app = StudioApplication(base_dir=tmp_path)
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", app, tmp_path

    server.shutdown()
    server.server_close()
    app.close()


class TestStudioServer:
    def test_root_redirect(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(base_url, headers={"User-Agent": "test"})
        # Follow redirect
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            assert "Luvio" in content

    def test_static_files(self, studio_server):
        base_url, _, _ = studio_server
        # CSS
        with urllib.request.urlopen(f"{base_url}/static/studio.css") as resp:
            assert resp.status == 200
            assert "text/css" in resp.headers.get("Content-Type", "")
        # JS
        with urllib.request.urlopen(f"{base_url}/static/studio.js") as resp:
            assert resp.status == 200
            assert "javascript" in resp.headers.get("Content-Type", "")

    def test_api_jobs_list(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_alpha"
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(job_id="job_alpha", input_path="test.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        with urllib.request.urlopen(f"{base_url}/api/jobs") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert "jobs" in data
            assert len(data["jobs"]) == 1
            assert data["jobs"][0]["job_id"] == "job_alpha"

    def test_api_jobs_get_status_404(self, studio_server):
        base_url, _, _ = studio_server
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/api/jobs/nonexistent")
        assert exc_info.value.code == 404

    def test_api_jobs_post_validation(self, studio_server):
        base_url, _, _ = studio_server
        # Missing input_path
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

    def test_api_inspect(self, studio_server):
        base_url, _, tmp_path = studio_server
        test_file = tmp_path / "sample.mp4"
        test_file.write_bytes(b"data")

        mock_info = MagicMock()
        mock_info.duration_seconds = 12.5
        mock_info.has_video = True
        mock_info.has_audio = True
        mock_info.video_codec = "h264"
        mock_info.audio_codec = "aac"

        with patch("app.studio.application.probe_media", return_value=mock_info):
            url = f"{base_url}/api/inspect?path={urllib.parse.quote(str(test_file))}"
            with urllib.request.urlopen(url) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["duration_seconds"] == 12.5
                assert data["has_video"] is True
                assert "quota_plan" in data

    def test_media_range_requests_206(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "media_job"
        (job_dir / "output").mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(
            job_id="media_job",
            input_path="test.mp4",
            artifacts={"final": "output/final.mp4"},
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Create dummy 1000-byte media file
        dummy_data = b"0123456789" * 100  # 1000 bytes
        (job_dir / "output" / "final.mp4").write_bytes(dummy_data)

        # 1. Full content request (no Range header -> 200 OK)
        req_full = urllib.request.Request(f"{base_url}/media/media_job/final")
        with urllib.request.urlopen(req_full) as resp:
            assert resp.status == 200
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert resp.headers.get("Content-Length") == "1000"
            assert resp.read() == dummy_data

        # 2. Standard range request: bytes=0-99 (100 bytes -> 206 Partial Content)
        req_range = urllib.request.Request(
            f"{base_url}/media/media_job/final",
            headers={"Range": "bytes=0-99"},
        )
        with urllib.request.urlopen(req_range) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Range") == "bytes 0-99/1000"
            assert resp.headers.get("Content-Length") == "100"
            chunk = resp.read()
            assert len(chunk) == 100
            assert chunk == dummy_data[0:100]

        # 3. Suffix range: bytes=500- (500 bytes -> 206 Partial Content)
        req_suffix = urllib.request.Request(
            f"{base_url}/media/media_job/final",
            headers={"Range": "bytes=500-"},
        )
        with urllib.request.urlopen(req_suffix) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Range") == "bytes 500-999/1000"
            assert resp.headers.get("Content-Length") == "500"
            assert resp.read() == dummy_data[500:]

        # 4. Unsatisfiable range -> 416
        req_unsat = urllib.request.Request(
            f"{base_url}/media/media_job/final",
            headers={"Range": "bytes=2000-3000"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_unsat)
        assert exc_info.value.code == 416

    def test_source_video_resolution_and_audio_input_flags(self, studio_server):
        base_url, app, tmp_path = studio_server
        uploads = tmp_path / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        src_video = uploads / "origin.mp4"
        src_video.write_bytes(b"source-video-bytes")
        src_audio = uploads / "origin.mp3"
        src_audio.write_bytes(b"source-audio-bytes")
        secret_file = uploads / "secret.txt"
        secret_file.write_text("nope", encoding="utf-8")

        video_job = tmp_path / "jobs" / "video_job"
        video_job.mkdir(parents=True, exist_ok=True)
        v2manifest.save_manifest(video_job, v2manifest.JobManifest(job_id="video_job", input_path=str(src_video)))

        audio_job = tmp_path / "jobs" / "audio_job"
        audio_job.mkdir(parents=True, exist_ok=True)
        v2manifest.save_manifest(audio_job, v2manifest.JobManifest(job_id="audio_job", input_path=str(src_audio)))

        bad_job = tmp_path / "jobs" / "bad_job"
        bad_job.mkdir(parents=True, exist_ok=True)
        v2manifest.save_manifest(bad_job, v2manifest.JobManifest(job_id="bad_job", input_path=str(secret_file)))

        video_status = app.get_status("video_job")
        assert video_status["has_source_media"] is True
        assert video_status["has_source_video"] is True
        assert video_status["source_is_video"] is True
        assert video_status["source_media_name"] == "origin.mp4"

        with urllib.request.urlopen(f"{base_url}/media/video_job/source_video") as resp:
            assert resp.status == 200
            assert resp.read() == b"source-video-bytes"

        audio_status = app.get_status("audio_job")
        assert audio_status["has_source_media"] is True
        assert audio_status["has_source_video"] is False
        assert audio_status["source_is_video"] is False

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/media/bad_job/source_video")
        assert exc_info.value.code == 403

    def test_thumbnail_endpoint_generates_and_serves_jpeg(self, studio_server):
        import subprocess

        from app.ffmpeg import find_ffmpeg

        try:
            ffmpeg = find_ffmpeg()
        except Exception:
            pytest.skip("ffmpeg not available")

        base_url, _app, tmp_path = studio_server
        uploads = tmp_path / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        src_video = uploads / "thumb_src.mp4"
        subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=160x90:d=1",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(src_video),
            ],
            check=True,
            timeout=15,
        )

        job_dir = tmp_path / "jobs" / "thumb_job"
        job_dir.mkdir(parents=True, exist_ok=True)
        v2manifest.save_manifest(job_dir, v2manifest.JobManifest(job_id="thumb_job", input_path=str(src_video)))

        with urllib.request.urlopen(f"{base_url}/media/thumb_job/thumbnail") as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            data = resp.read()
            assert data.startswith(b"\xff\xd8")

        cached = job_dir / "source" / "thumbnail.jpg"
        assert cached.is_file() and cached.stat().st_size > 0

    def test_media_path_traversal_rejected(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "media_job"
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(job_id="media_job", input_path="test.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        traversal_attempts = [
            "../../secret.txt",
            "..\\..\\secret.txt",
            "C:\\Windows\\win.ini",
            "C:secret.txt",
            "\\\\server\\share\\test.mp4",
            "\\\\?\\C:\\secret.txt",
            "\\\\?\\UNC\\server\\share\\test.mp4",
        ]
        for attempt in traversal_attempts:
            url = f"{base_url}/media/media_job/{urllib.parse.quote(attempt)}"
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(url)
            assert exc_info.value.code in (400, 403, 404), f"Failed to reject: {attempt}"

    def test_media_client_abort_releases_handle(self, studio_server):
        """Simulate client rapidly scrubbing and aborting range requests mid-stream."""
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "abort_job"
        (job_dir / "output").mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(
            job_id="abort_job",
            input_path="test.mp4",
            artifacts={"final": "output/final.mp4"},
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Create a 2MB media file so streaming requires multiple 64KB chunks
        target_file = job_dir / "output" / "final.mp4"
        target_file.write_bytes(b"A" * (2 * 1024 * 1024))

        import http.client
        import time

        port = int(base_url.split(":")[-1])
        # Open connections, request partial content, read small slice, then abruptly close connection
        for _ in range(5):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/media/abort_job/final", headers={"Range": "bytes=0-1000000"})
            resp = conn.getresponse()
            assert resp.status == 206
            _ = resp.read(1024)
            conn.close()  # Abrupt client abort mid-stream

        time.sleep(0.1)
        # On Windows, if any thread holds the handle open, opening in r+b raises WinError 32
        with open(target_file, "r+b") as f:
            f.write(b"B")

    def test_api_upload_roundtrip(self, studio_server):
        base_url, _, tmp_path = studio_server
        payload = b"0123456789" * 100  # 1000 bytes
        url = f"{base_url}/api/upload?filename={urllib.parse.quote('clip.mp4')}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "video/mp4"}, method="POST")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["filename"] == "clip.mp4"
            assert data["size"] == len(payload)
            saved = Path(data["path"])
            assert saved.is_file()
            assert saved.read_bytes() == payload
            # Must stay inside the app base_dir uploads folder (no traversal).
            assert str(saved.resolve()).startswith(str(tmp_path.resolve()))

    def test_api_upload_sanitizes_traversal(self, studio_server):
        base_url, _, tmp_path = studio_server
        url = f"{base_url}/api/upload?filename={urllib.parse.quote('../../secret.txt')}"
        req = urllib.request.Request(url, data=b"hello", headers={"Content-Type": "video/mp4"}, method="POST")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["filename"] == "secret.txt"
            saved = Path(data["path"])
            assert saved.parent.name == "uploads"
            assert saved.is_file()

    def test_api_upload_rejects_empty_body(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(f"{base_url}/api/upload?filename=x.mp4", data=b"", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

    def test_sse_snapshot_and_live_event(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "sse_job"
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(
            job_id="sse_job",
            input_path="test.mp4",
            status="TRANSCRIBED",
            completed_stages=["SOURCE_READY", "TRANSCRIBED"],
        )
        v2manifest.save_manifest(job_dir, manifest)

        # Open SSE stream in a background thread or socket
        import http.client

        port = int(base_url.split(":")[-1])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/jobs/sse_job/events")
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in resp.headers.get("Content-Type", "")

        # 1. First event should be the snapshot
        line1 = resp.fp.readline().decode("utf-8")
        line2 = resp.fp.readline().decode("utf-8")
        assert "event: snapshot" in line1
        assert "sse_job" in line2

        # 2. Push a stage event via app
        app.emit_event(
            "sse_job",
            {
                "event": "stage_completed",
                "job_id": "sse_job",
                "stage": "SEGMENTED",
            },
        )

        # Skip blank line separator
        resp.fp.readline()

        # Read live event
        ev_line = resp.fp.readline().decode("utf-8")
        data_line = resp.fp.readline().decode("utf-8")
        assert "event: stage_completed" in ev_line
        assert "SEGMENTED" in data_line

        conn.close()

    def test_invalid_job_id_returns_bad_request(self, studio_server):
        base_url, _, _ = studio_server
        # 1. Job status with path traversal
        req = urllib.request.Request(f"{base_url}/api/jobs/invalid..id")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

        # 2. Job segments with path traversal
        req = urllib.request.Request(f"{base_url}/api/jobs/invalid..id/segments")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

        # 3. Media artifact with path traversal in job_id
        req = urllib.request.Request(f"{base_url}/media/invalid..id/final")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

    def test_api_options_contains_delete(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(f"{base_url}/api/jobs", method="OPTIONS")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 204
            allowed = resp.headers.get("Access-Control-Allow-Methods", "")
            assert "DELETE" in allowed

    def test_api_delete_job_success(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_to_delete"
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(job_id="job_to_delete", input_path="dummy.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        assert job_dir.exists()

        # Delete is irreversible, so the endpoint requires the job id echoed
        # back in ?confirm=. See test_studio_delete_confirm_server.py.
        req = urllib.request.Request(f"{base_url}/api/jobs/job_to_delete?confirm=job_to_delete", method="DELETE")
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data.get("deleted") is True
            assert data.get("job_id") == "job_to_delete"

        assert not job_dir.exists()

    def test_api_delete_job_post_fallback(self, studio_server):
        base_url, app, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_post_delete"
        job_dir.mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(job_id="job_post_delete", input_path="dummy.mp4")
        v2manifest.save_manifest(job_dir, manifest)

        assert job_dir.exists()

        req = urllib.request.Request(
            f"{base_url}/api/jobs/job_post_delete/delete?confirm=job_post_delete",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data.get("deleted") is True

        assert not job_dir.exists()

    def test_api_delete_job_not_found(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(f"{base_url}/api/jobs/nonexistent_123?confirm=nonexistent_123", method="DELETE")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 404

    def test_api_delete_job_requires_confirmation(self, studio_server):
        """A bare DELETE is refused outright, before the job is even looked up."""
        base_url, _, tmp_path = studio_server
        job_dir = tmp_path / "jobs" / "job_unconfirmed"
        job_dir.mkdir(parents=True, exist_ok=True)
        v2manifest.save_manifest(job_dir, v2manifest.JobManifest(job_id="job_unconfirmed", input_path="dummy.mp4"))

        req = urllib.request.Request(f"{base_url}/api/jobs/job_unconfirmed", method="DELETE")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)

        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body["code"] == "delete_confirmation_required"
        assert job_dir.exists(), "an unconfirmed delete destroyed the job"


class TestStudioConfigEndpoint:
    """GET/POST /api/config — read-only view of, and persistence to, .env."""

    def _post(self, base_url, payload):
        req = urllib.request.Request(
            f"{base_url}/api/config",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_get_config_returns_real_config_shape(self, studio_server):
        base_url, _, _ = studio_server
        with urllib.request.urlopen(f"{base_url}/api/config") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
        s = data["settings"]
        assert s["models"]["transcribe"]
        assert s["models"]["translation"]
        assert s["models"]["tts"]
        assert s["models"]["repair"]
        assert "log_level" in s["system"]
        assert s["defaults"]["target_language"] == "fa"
        assert s["defaults"]["default_voice"]

    def test_get_config_never_exposes_api_keys(self, studio_server):
        base_url, _, _ = studio_server
        with urllib.request.urlopen(f"{base_url}/api/config") as resp:
            body = resp.read().decode("utf-8")
        assert "google_api_key" not in body
        assert "GOOGLE_API_KEY" not in body

    def test_post_config_persists_to_env(self, studio_server, tmp_path, monkeypatch):
        base_url, app, _ = studio_server
        import app.config as config_mod

        # Isolate os.environ: update_settings writes accepted values back into it.
        monkeypatch.setattr(config_mod.os, "environ", dict(config_mod.os.environ))

        env_file = tmp_path / "studio_test.env"
        env_file.write_text(
            "# keep this comment\nGOOGLE_API_KEY=super-secret\nDUB_LOG_LEVEL=WARNING\n",
            encoding="utf-8",
        )
        # update_settings imports update_env_file at call time, so patching the
        # module attribute redirects the write to our temp file.
        real_update = config_mod.update_env_file
        monkeypatch.setattr(
            config_mod,
            "update_env_file",
            lambda updates, path=".env": real_update(updates, env_file),
        )

        result = self._post(base_url, {"settings": {"log_level": "DEBUG"}})
        assert result["status"] == "saved"
        assert result["settings"]["system"]["log_level"] == "DEBUG"

        saved = env_file.read_text(encoding="utf-8")
        assert "DUB_LOG_LEVEL=DEBUG" in saved
        assert "# keep this comment" in saved
        # The secret must survive untouched.
        assert "GOOGLE_API_KEY=super-secret" in saved
        # And the change must be live in memory for new jobs.
        assert app.get_settings()["system"]["log_level"] == "DEBUG"

    def test_post_config_rejects_secret_field(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/config",
            data=json.dumps({"settings": {"google_api_key": "leaked"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        assert "google_api_key" in exc_info.value.read().decode("utf-8")

    def test_post_config_rejects_invalid_value(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/config",
            data=json.dumps({"settings": {"log_level": "NOPE"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400

    def test_post_config_requires_settings_object(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/config",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400


class TestSanitizeJobId:
    """A user-supplied job title becomes a directory name, so it is sanitised."""

    def test_strips_path_separators_and_traversal(self):
        from app.studio.application import sanitize_job_id

        assert "/" not in sanitize_job_id("../../etc/passwd")
        assert "\\" not in sanitize_job_id(r"..\..\windows\system32")
        assert sanitize_job_id("../../etc/passwd") == "passwd"

    def test_replaces_reserved_and_control_characters(self):
        from app.studio.application import sanitize_job_id

        out = sanitize_job_id('a<b>c:d"e|f?g*h\x00i')
        assert not set(out) & set('<>:"/\\|?*')
        assert "\x00" not in out

    def test_collapses_whitespace_and_strips_dots(self):
        from app.studio.application import sanitize_job_id

        assert sanitize_job_id("  My Great Video  ") == "My_Great_Video"
        assert sanitize_job_id("...hidden...") == "hidden"

    def test_bounds_length(self):
        from app.studio.application import sanitize_job_id

        assert len(sanitize_job_id("x" * 500)) <= 96

    @pytest.mark.parametrize("bad", ["", "   ", "..", ".", "___"])
    def test_rejects_names_that_reduce_to_nothing(self, bad):
        from app.errors import ConfigurationError
        from app.studio.application import sanitize_job_id

        with pytest.raises(ConfigurationError):
            sanitize_job_id(bad)


class TestStudioServerSourceUrl:
    """Test POST /api/jobs source_url acceptance, mutual exclusion, error codes, and scrubbing."""

    def test_accepted_source_url_returns_202_promptly(self, studio_server):
        base_url, app, _ = studio_server
        mock_status = {"job_id": "youtube_test123", "status": "SOURCE_READY", "source_url": "https://example.com/v1"}
        with patch.object(app, "start_job", return_value=mock_status) as mock_start:
            req = urllib.request.Request(
                f"{base_url}/api/jobs",
                data=json.dumps({"source_url": "https://example.com/watch?v=test123"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                assert resp.status == 202
                body = json.loads(resp.read().decode("utf-8"))
                assert body["status"] == "started"
                assert body["job"]["job_id"] == "youtube_test123"
            mock_start.assert_called_once()
            called_req = mock_start.call_args[0][0]
            assert called_req.source_url == "https://example.com/watch?v=test123"
            assert called_req.input_path is None

    def test_both_sources_given_returns_400_with_code(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=json.dumps(
                {
                    "input_path": "video.mp4",
                    "source_url": "https://example.com/video.mp4",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body["code"] == "conflicting_sources"
        assert body["status"] == 400
        assert "Cannot provide both" in body["error"]

    def test_neither_source_given_returns_400_with_code(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body["code"] == "missing_source"
        assert body["status"] == 400
        assert "Must provide exactly one" in body["error"]

    def test_invalid_url_returns_400_with_code(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=json.dumps({"source_url": "http://localhost/watch?v=test123"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 400
        body = json.loads(exc_info.value.read().decode("utf-8"))
        assert body["code"] == "invalid_url"
        assert body["status"] == 400
        assert "localhost" in body["error"]

    def test_start_job_error_is_scrubbed_in_response(self, studio_server):
        base_url, app, _ = studio_server
        sensitive_msg = "Error reaching https://video.googlevideo.com/videoplayback?expire=123&token=SECRET_LEAK&v=test"
        with patch.object(app, "start_job", side_effect=RuntimeError(sensitive_msg)):
            req = urllib.request.Request(
                f"{base_url}/api/jobs",
                data=json.dumps({"source_url": "https://example.com/watch?v=test"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req)
            assert exc_info.value.code == 400
            body = json.loads(exc_info.value.read().decode("utf-8"))
            assert body["status"] == 400
            assert "SECRET_LEAK" not in body["error"]
            assert "token=***" in body["error"]

    def test_url_encoded_job_id_routes(self, studio_server):
        base_url, _, tmp_path = studio_server
        job_id = "British Humour 😂 #shorts"
        job_dir = tmp_path / "jobs" / job_id
        (job_dir / "output").mkdir(parents=True, exist_ok=True)
        manifest = v2manifest.JobManifest(
            job_id=job_id,
            input_path="test.mp4",
            artifacts={"final": "output/final.mp4"},
        )
        v2manifest.save_manifest(job_dir, manifest)
        (job_dir / "output" / "final.mp4").write_bytes(b"mp4bytes")

        encoded = urllib.parse.quote(job_id, safe="")

        with urllib.request.urlopen(f"{base_url}/api/jobs/{encoded}") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["job"]["job_id"] == job_id

        with urllib.request.urlopen(f"{base_url}/api/jobs/{encoded}/segments") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["job_id"] == job_id

        with urllib.request.urlopen(f"{base_url}/media/{encoded}/final") as resp:
            assert resp.status == 200
            assert resp.read() == b"mp4bytes"


def test_run_studio_server_port_in_use_clean_exit(tmp_path, capsys):
    """run_studio_server prints a clear message and cleans up on EADDRINUSE."""
    import errno

    from app.studio.server import run_studio_server

    app = StudioApplication(base_dir=tmp_path)
    blocker = create_server(app, host="127.0.0.1", port=0)
    port = blocker.server_address[1]
    try:
        with pytest.raises(SystemExit) as exc_info:
            run_studio_server(port=port, base_dir=tmp_path, open_browser=False)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert f"Port {port} is already in use" in err
        assert "--port" in err
    finally:
        blocker.server_close()
        app.close()

    with patch("app.studio.server.create_server", side_effect=OSError(errno.EACCES, "denied")):
        with pytest.raises(OSError) as exc_info:
            run_studio_server(port=port, base_dir=tmp_path, open_browser=False)
        assert exc_info.value.errno == errno.EACCES
