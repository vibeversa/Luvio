"""Unit tests for offline job integrity validator (app.orchestration.validator)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from app.domain.enums import PipelineState
from app.orchestration import manifest as v2manifest
from app.orchestration.validator import validate_job_dir


def test_validator_fully_valid_job() -> None:
    """Case (a): Fully valid manifest with existing input file and correct sha256."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"sample video bytes")

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="valid-job-01",
            input_path=input_file,
        )

        report = validate_job_dir(job_dir)
        assert report.ok is True
        assert len(report.checks) == 13
        for check in report.checks:
            assert check.ok is True, f"Check {check.name} failed with detail: {check.detail}"

        as_dict = report.to_dict()
        assert as_dict["ok"] is True
        assert len(as_dict["checks"]) == 13


def test_validator_missing_input_file() -> None:
    """Case (b): Missing input file -> report.ok is False and input_file_exists ok=False."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "nonexistent.mp4"

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="missing-input-job",
            input_path=input_file,
        )

        report = validate_job_dir(job_dir)
        assert report.ok is False

        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["input_file_exists"].ok is False
        assert "does not exist" in checks_by_name["input_file_exists"].detail


def test_validator_sha256_mismatch() -> None:
    """Case (c): sha256 mismatch -> report.ok is False and input_sha256_matches ok=False."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"original content")

        job_dir, manifest = v2manifest.create_job(
            base=base_dir,
            job_id="sha-mismatch-job",
            input_path=input_file,
        )

        # Corrupt sha256 recorded in manifest
        manifest.input_sha256 = "0" * 64
        v2manifest.save_manifest(job_dir, manifest)

        report = validate_job_dir(job_dir)
        assert report.ok is False

        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["input_sha256_matches"].ok is False
        assert "sha256 mismatch" in checks_by_name["input_sha256_matches"].detail


def test_validator_legacy_manifest_without_failure_key() -> None:
    """Case (d): Old manifest without 'failure' key -> loads fine, report.ok True, failure_dict_shape ok=True with skipped detail."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"content for legacy manifest")

        job_dir, manifest = v2manifest.create_job(
            base=base_dir,
            job_id="legacy-job",
            input_path=input_file,
        )

        # Remove "failure" key from raw JSON on disk
        m_path = v2manifest.manifest_path(job_dir)
        raw_dict = json.loads(m_path.read_text(encoding="utf-8"))
        raw_dict.pop("failure", None)
        m_path.write_text(json.dumps(raw_dict, indent=2), encoding="utf-8")

        report = validate_job_dir(job_dir)
        assert report.ok is True

        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["failure_dict_shape"].ok is True
        assert checks_by_name["failure_dict_shape"].detail == "no failure recorded"


def test_validator_missing_manifest_file() -> None:
    """Job directory without manifest.json reports manifest_exists=False without raising."""
    with tempfile.TemporaryDirectory() as tmp:
        empty_job_dir = Path(tmp) / "empty-job"
        empty_job_dir.mkdir(parents=True, exist_ok=True)

        report = validate_job_dir(empty_job_dir)
        assert report.ok is False
        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["manifest_exists"].ok is False
        assert checks_by_name["manifest_parses"].ok is False


def test_validator_completed_stages_sequence_violation() -> None:
    """Out-of-order completed_stages fail completed_stages_valid check."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"content")

        job_dir, manifest = v2manifest.create_job(
            base=base_dir,
            job_id="order-job",
            input_path=input_file,
        )

        manifest.completed_stages = ["TRANSLATED", "SOURCE_READY"]  # out of order
        v2manifest.save_manifest(job_dir, manifest)

        report = validate_job_dir(job_dir)
        assert report.ok is False
        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["completed_stages_valid"].ok is False


def test_validator_completed_job_missing_output() -> None:
    """Completed job without existing output file fails output_file_exists_when_completed."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"content")

        job_dir, manifest = v2manifest.create_job(
            base=base_dir,
            job_id="completed-missing-output",
            input_path=input_file,
            output_path=base_dir / "output.mp4",
        )

        manifest.status = PipelineState.COMPLETED.value
        v2manifest.save_manifest(job_dir, manifest)

        report = validate_job_dir(job_dir)
        assert report.ok is False
        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["output_file_exists_when_completed"].ok is False


def test_validator_invalid_failure_shape() -> None:
    """Manifest with malformed failure dictionary fails failure_dict_shape."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"content")

        job_dir, manifest = v2manifest.create_job(
            base=base_dir,
            job_id="malformed-failure",
            input_path=input_file,
        )

        manifest.failure = {"code": 123, "retryable": "not-bool"}  # type: ignore[dict-item]
        v2manifest.save_manifest(job_dir, manifest)

        report = validate_job_dir(job_dir)
        assert report.ok is False
        checks_by_name = {c.name: c for c in report.checks}
        assert checks_by_name["failure_dict_shape"].ok is False
