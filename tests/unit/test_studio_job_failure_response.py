"""Unit tests for structured failure metadata in StudioApplication get_status response."""

from __future__ import annotations

import tempfile
from pathlib import Path

from app.domain.enums import PipelineState
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication


def test_job_detail_response_includes_failure_metadata() -> None:
    """get_status includes the structured failure dictionary when manifest has failure populated."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        job_id = "failed-job-detail"
        job_dir = base_dir / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        expected_failure = {
            "code": "url_validation_failed",
            "retryable": False,
            "suggested_actions": ["check_input_path"],
            "message": "Invalid URL host provided",
        }

        manifest = v2manifest.JobManifest(
            job_id=job_id,
            status=PipelineState.FAILED.value,
            failed_stage=PipelineState.SOURCE_READY.value,
            error="Invalid URL host provided",
            failure=expected_failure,
        )
        v2manifest.save_manifest(job_dir, manifest)

        with StudioApplication(base_dir=base_dir) as app:
            response = app.get_status(job_id)

        assert "failure" in response
        assert response["failure"] == expected_failure


def test_job_detail_response_handles_none_failure() -> None:
    """get_status sets failure to None when manifest.failure is None."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        job_id = "healthy-job-detail"
        job_dir = base_dir / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        manifest = v2manifest.JobManifest(
            job_id=job_id,
            status=PipelineState.SOURCE_READY.value,
            failure=None,
        )
        v2manifest.save_manifest(job_dir, manifest)

        with StudioApplication(base_dir=base_dir) as app:
            response = app.get_status(job_id)

        assert "failure" in response
        assert response["failure"] is None
