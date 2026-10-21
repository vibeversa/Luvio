"""Unit tests for StudioApplication.validate_job and GET /api/jobs/<id>/validate."""

from __future__ import annotations

import json
import tempfile
import threading
import urllib.request
from pathlib import Path

import pytest

from app.orchestration import manifest as v2manifest
from app.orchestration.validator import ValidationReport
from app.studio.application import StudioApplication
from app.studio.server import create_server


def test_validate_job_valid() -> None:
    """(a) Build temp job dir with valid manifest, assert validate_job returns ValidationReport with ok=True."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "input.mp4"
        input_file.write_bytes(b"mock video data")

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="valid-app-job",
            input_path=input_file,
        )

        with StudioApplication(base_dir=base_dir) as app:
            report = app.validate_job("valid-app-job")

        assert isinstance(report, ValidationReport)
        assert report.ok is True


def test_validate_job_missing_input_file() -> None:
    """(b) Build temp job dir with missing input file, assert report.ok=False and input_file_exists ok=False."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "does_not_exist.mp4"

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="missing-input-app-job",
            input_path=input_file,
        )

        with StudioApplication(base_dir=base_dir) as app:
            report = app.validate_job("missing-input-app-job")

        assert isinstance(report, ValidationReport)
        assert report.ok is False
        checks = {c.name: c for c in report.checks}
        assert checks["input_file_exists"].ok is False


def test_validate_job_nonexistent_job_id() -> None:
    """Third test: Nonexistent job_id returns a report with manifest_exists ok=False."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)

        with StudioApplication(base_dir=base_dir) as app:
            report = app.validate_job("nonexistent-job")

        assert isinstance(report, ValidationReport)
        assert report.ok is False
        checks = {c.name: c for c in report.checks}
        assert checks["manifest_exists"].ok is False


@pytest.fixture
def temp_studio_server():
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        app = StudioApplication(base_dir=base_dir)
        server = create_server(app, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        yield f"http://127.0.0.1:{port}", app, base_dir

        server.shutdown()
        server.server_close()
        app.close()


def test_get_validate_endpoint_http(temp_studio_server) -> None:
    """GET /api/jobs/<job_id>/validate returns HTTP 200 with report JSON."""
    base_url, _app, base_dir = temp_studio_server
    input_file = base_dir / "valid.mp4"
    input_file.write_bytes(b"content")

    v2manifest.create_job(
        base=base_dir,
        job_id="http-test-job",
        input_path=input_file,
    )

    req = urllib.request.Request(f"{base_url}/api/jobs/http-test-job/validate")
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 200
        data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert "checks" in data
        assert any(c["name"] == "manifest_exists" and c["ok"] is True for c in data["checks"])
