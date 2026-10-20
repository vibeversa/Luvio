"""Unit test for DOWNLOADING status during URL ingestion."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from app.domain.enums import PipelineState
from app.orchestration import manifest as v2manifest
from app.studio.ingest import execute_source_download


def test_manifest_status_is_downloading_during_download() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        job_id = "test-dl-status"
        job_dir, _ = v2manifest.create_job(
            base_dir,
            job_id=job_id,
            input_path=base_dir / "in.mp4",
            output_path=base_dir / "out.mp4",
            source_url="https://example.com/video",
        )
        target_input = job_dir / "source" / "input.mp4"
        observed_status: list[str] = []

        def fake_download(*args: object, **kwargs: object) -> Path:
            on_disk = v2manifest.load_manifest(job_dir)
            observed_status.append(on_disk.status)
            target_input.parent.mkdir(parents=True, exist_ok=True)
            target_input.write_bytes(b"dummy video")
            return target_input

        with patch("app.studio.ingest.download_media_url", side_effect=fake_download):
            final = execute_source_download(
                normalized_url="https://example.com/video",
                target_input_path=target_input,
                job_dir=job_dir,
                job_id=job_id,
            )

        assert observed_status == [PipelineState.DOWNLOADING.value]
        after_download = v2manifest.load_manifest(job_dir)
        assert after_download.status == PipelineState.SOURCE_READY.value
        assert final == target_input
