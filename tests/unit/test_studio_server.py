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
