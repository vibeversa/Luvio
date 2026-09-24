import json
import threading
import urllib.request
import urllib.error
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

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
            assert "youtube-dub" in content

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
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "video/mp4"}, method="POST"
        )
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
        req = urllib.request.Request(
            url, data=b"hello", headers={"Content-Type": "video/mp4"}, method="POST"
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["filename"] == "secret.txt"
            saved = Path(data["path"])
            assert saved.parent.name == "uploads"
            assert saved.is_file()

    def test_api_upload_rejects_empty_body(self, studio_server):
        base_url, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/upload?filename=x.mp4", data=b"", method="POST"
        )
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
        app.emit_event("sse_job", {
            "event": "stage_completed",
            "job_id": "sse_job",
            "stage": "SEGMENTED",
        })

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

        req = urllib.request.Request(f"{base_url}/api/jobs/job_to_delete", method="DELETE")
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
            f"{base_url}/api/jobs/job_post_delete/delete",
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
        req = urllib.request.Request(f"{base_url}/api/jobs/nonexistent_123", method="DELETE")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 404



