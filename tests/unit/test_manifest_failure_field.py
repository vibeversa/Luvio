"""Unit tests for JobManifest failure field and persistence."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.domain.enums import PipelineState
from app.errors import MediaDownloadError, UrlValidationError
from app.orchestration import manifest as v2manifest
from app.orchestration.manifest import JobManifest
from app.studio.ingest import execute_source_download


def test_job_manifest_failure_field_round_trip() -> None:
    """JobManifest serializes and deserializes failure metadata dict."""
    failure_payload = {
        "code": "url_validation_failed",
        "retryable": False,
        "suggested_actions": ("check_input_path", "verify_url"),
        "message": "Invalid URL host",
    }
    manifest = JobManifest(
        job_id="test-job-fail",
        failure=failure_payload,
    )

    d = manifest.to_dict()
    assert "failure" in d
    assert d["failure"] == failure_payload

    restored = JobManifest.from_dict(d)
    assert restored.failure == failure_payload


def test_job_manifest_backward_compat_missing_failure() -> None:
    """Older manifests serialized without failure field deserialize with failure=None."""
    raw_data = {
        "job_id": "legacy-job",
        "input_path": "/path/in.mp4",
        "output_path": "/path/out.mp4",
        "status": PipelineState.SOURCE_READY.value,
    }
    assert "failure" not in raw_data

    manifest = JobManifest.from_dict(raw_data)
    assert manifest.failure is None

    # Non-dict failure values also cleanly default to None
    raw_data_invalid = dict(raw_data, failure="not-a-dict")
    manifest_invalid = JobManifest.from_dict(raw_data_invalid)
    assert manifest_invalid.failure is None


def test_execute_source_download_failure_persists_failure_dict() -> None:
    """execute_source_download captures failure metadata into manifest on exception."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        job_id = "test-fail-manifest"
        job_dir, _ = v2manifest.create_job(
            base_dir,
            job_id=job_id,
            input_path=base_dir / "in.mp4",
            output_path=base_dir / "out.mp4",
            source_url="https://example.com/video",
        )
        target_input = job_dir / "source" / "input.mp4"

        runner_called = False

        def failing_runner(*args: object, **kwargs: object) -> None:
            nonlocal runner_called
            runner_called = True
            raise UrlValidationError("Invalid URL host")

        with (
            patch("app.media.download.find_ytdlp", return_value=Path("yt-dlp")),
            pytest.raises(MediaDownloadError),
        ):
            execute_source_download(
                normalized_url="https://example.com/video",
                target_input_path=target_input,
                job_dir=job_dir,
                job_id=job_id,
                runner=failing_runner,
            )

        assert runner_called

        manifest = v2manifest.load_manifest(job_dir)
        assert manifest.status == PipelineState.FAILED.value
        assert manifest.failed_stage == PipelineState.SOURCE_READY.value
        assert manifest.failure is not None
        assert manifest.failure["code"] == "url_validation_failed"
        assert manifest.failure["retryable"] is False
