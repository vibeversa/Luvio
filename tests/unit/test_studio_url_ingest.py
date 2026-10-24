"""Unit tests for StudioApplication source URL ingestion, ownership, resume, and lifecycle.

All tests operate within temporary directories with fake downloader runners.
Never makes real network requests or invokes yt-dlp.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.domain.enums import PipelineState
from app.errors import ConfigurationError, InputMediaError, MediaDownloadError
from app.ffmpeg import MediaInfo
from app.orchestration import manifest as v2manifest
from app.orchestration.rerun import plan_rerun
from app.studio.application import StudioApplication, StudioJobRequest
from app.util.process_manager import JobCancelledError


@pytest.fixture
def dummy_media_info() -> MediaInfo:
    return MediaInfo(
        duration_seconds=30.0,
        has_video=True,
        has_audio=True,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate=44100,
        audio_channels=2,
    )


@pytest.fixture(autouse=True)
def mock_find_ytdlp(dummy_media_info: MediaInfo):
    with (
        patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"),
        patch("app.ffmpeg.probe_media", return_value=dummy_media_info),
        patch("app.media.download.probe_media", return_value=dummy_media_info),
        patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
    ):
        yield


def make_fake_runner(fail: bool = False, raw_error: str = ""):
    calls: list[list[str]] = []

    def _runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if fail:
            err = raw_error or "ERROR: Failed fetching https://sn.googlevideo.com/playback?sig=secret123&token=priv456"
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err)
        work_dir = Path(cmd[cmd.index("-o") + 1]).parent
        out_file = work_dir / "downloaded.mp4"
        out_file.write_bytes(b"dummy mp4 video bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout="Downloaded", stderr="")

    _runner.calls = calls  # type: ignore[attr-defined]
    return _runner


class TestStudioUrlIngest:
    """Test suite for URL ingestion through StudioApplication."""

    def test_manifest_fields_and_sha256_after_download(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ#t=45"

        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "url_test_job_dubbed.mp4"

            req = StudioJobRequest(
                source_url=url,
                job_id="url_test_job",
                job_dir=tmp_path,
            )
            app.run_job_sync(req)

        job_dir = tmp_path / "jobs" / "url_test_job"
        assert (job_dir / "manifest.json").exists()

        manifest = v2manifest.load_manifest(job_dir)
        # Fragment must be stripped
        assert manifest.source_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        expected_path = (tmp_path / "uploads" / "url_test_job.mp4").resolve()
        assert Path(manifest.input_path).resolve() == expected_path
        assert expected_path.exists()
        assert expected_path.read_bytes() == b"dummy mp4 video bytes"
        # Hash matches file
        assert manifest.input_sha256 == v2manifest.sha256_file(expected_path)
        # source_url must NOT be inside params
        assert "source_url" not in manifest.params
        assert len(runner.calls) == 1

    def test_cookies_forwarded_to_downloader(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        cookie_file = tmp_path / "custom_cookies.txt"
        cookie_file.write_text("# Netscape HTTP Cookie File", encoding="utf-8")

        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "cookies_test_dubbed.mp4"

            req = StudioJobRequest(
                source_url=url,
                job_id="cookies_test",
                job_dir=tmp_path,
                cookies_path=cookie_file,
            )
            app.run_job_sync(req)

        assert len(runner.calls) == 1
        cmd = runner.calls[0]
        assert "--cookies" in cmd
        assert cmd[cmd.index("--cookies") + 1] == str(cookie_file.resolve())

    def test_input_path_ownership_and_delete(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "owner_job_dubbed.mp4"
            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="owner_job",
                job_dir=tmp_path,
            )
            app.run_job_sync(req)

            source_file = tmp_path / "uploads" / "owner_job.mp4"
            assert source_file.exists()

            # Deleting the job deletes its source video
            del_res = app.delete_job("owner_job")
            assert not source_file.exists()
            assert any("owner_job.mp4" in f for f in del_res["deleted_files"])

    def test_duplicate_url_job_ownership_and_isolation(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            output_file = tmp_path / "uploads" / "orig_job_dubbed.mp4"
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_bytes(b"dubbed-bytes")
            mock_run_job.return_value = output_file

            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="orig_job",
                output_path=output_file,
                job_dir=tmp_path,
            )
            app.run_job_sync(req)

            orig_source = tmp_path / "uploads" / "orig_job.mp4"
            assert orig_source.exists()
            assert len(runner.calls) == 1

            # Duplicate the job
            dup_report = app.preview_duplicate(
                "orig_job",
                {"target_language": "es"},
                new_job_id="copy_job",
                base_dir=tmp_path,
            )
            assert dup_report["new_job_id"] == "copy_job"

            # Execute duplicate job
            app.duplicate_job_sync(
                "orig_job",
                {"target_language": "es"},
                new_job_id="copy_job",
                base_dir=tmp_path,
            )

            # Duplicate must NOT have called the downloader!
            assert len(runner.calls) == 1

            copy_source = tmp_path / "uploads" / "copy_job.mp4"
            assert copy_source.exists()
            assert orig_source.exists()

            # Verify copy manifest preserves source_url metadata
            copy_manifest = v2manifest.load_manifest(tmp_path / "jobs" / "copy_job")
            assert copy_manifest.source_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

            # Deleting the copy leaves original's source and output intact
            app.delete_job("copy_job")
            assert not copy_source.exists()
            assert orig_source.exists()
            assert output_file.exists()

    def test_resume_skip_download_when_already_downloaded(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "res_job_dubbed.mp4"

            req1 = StudioJobRequest(
                source_url=url,
                job_id="res_job",
                job_dir=tmp_path,
            )
            app.run_job_sync(req1)
            assert len(runner.calls) == 1

            # Second identical run with resume=True
            req2 = StudioJobRequest(
                source_url=url,
                job_id="res_job",
                resume=True,
                job_dir=tmp_path,
            )
            app.run_job_sync(req2)
            # Downloader must NOT have been called a second time
            assert len(runner.calls) == 1

    def test_resume_url_mismatch_refusal(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "mismatch_job_dubbed.mp4"

            req1 = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=firstVideo123",
                job_id="mismatch_job",
                job_dir=tmp_path,
            )
            app.run_job_sync(req1)

            # Different URL for same job_id must be refused
            req2 = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=secondVideo999",
                job_id="mismatch_job",
                resume=True,
                job_dir=tmp_path,
            )
            with pytest.raises(ConfigurationError) as exc_info:
                app.run_job_sync(req2)
            assert "different source URL" in str(exc_info.value)
            assert "Refusing to overwrite" in str(exc_info.value)

    def test_resume_missing_file_failure(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        runner = make_fake_runner()
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "missing_job_dubbed.mp4"

            req1 = StudioJobRequest(
                source_url=url,
                job_id="missing_job",
                job_dir=tmp_path,
            )
            app.run_job_sync(req1)

            # Manually delete the source media
            source_file = tmp_path / "uploads" / "missing_job.mp4"
            source_file.unlink()

            # Attempt to resume: must fail clearly without re-downloading
            req2 = StudioJobRequest(
                source_url=url,
                job_id="missing_job",
                resume=True,
                job_dir=tmp_path,
            )
            with pytest.raises(InputMediaError) as exc_info:
                app.run_job_sync(req2)
            assert "source media file is missing" in str(exc_info.value)
            assert "submit the job again" in str(exc_info.value)
            # Runner was NOT called to re-download
            assert len(runner.calls) == 1

    def test_rerun_never_calls_downloader_and_nothing_changed_refused(
        self, tmp_path: Path, dummy_media_info: MediaInfo
    ) -> None:
        runner = make_fake_runner()
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "uploads" / "rerun_job_dubbed.mp4"

            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="rerun_job",
                job_dir=tmp_path,
                target_language="fa",
            )
            app.run_job_sync(req)
            assert len(runner.calls) == 1

            # Re-run with changed target_language
            app.rerun_job_sync("rerun_job", {"target_language": "es"}, base_dir=tmp_path)
            # Downloader must not have been called
            assert len(runner.calls) == 1

            # Re-run with nothing changed must be refused by plan_rerun
            manifest = v2manifest.load_manifest(tmp_path / "jobs" / "rerun_job")
            recorded = manifest.params
            with pytest.raises(ConfigurationError) as exc_info:
                plan_rerun(recorded, {"target_language": "es"})
            assert "nothing to re-run" in str(exc_info.value)

    def test_old_manifest_without_source_url(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        # Create an old manifest file manually that does not have source_url
        job_dir = tmp_path / "jobs" / "old_job"
        job_dir.mkdir(parents=True, exist_ok=True)
        input_video = tmp_path / "old_source.mp4"
        input_video.write_bytes(b"old source")

        manifest = v2manifest.JobManifest(
            job_id="old_job",
            input_path=str(input_video),
            input_sha256=v2manifest.sha256_file(input_video),
            output_path=str(tmp_path / "old_out.mp4"),
            source_language="en",
            target_language="fa",
            status=PipelineState.COMPLETED.value,
            completed_stages=["SOURCE_READY", "COMPLETED"],
            params={"source_language": "en", "target_language": "fa", "output_path": str(tmp_path / "old_out.mp4")},
        )
        v2manifest.save_manifest(job_dir, manifest)

        runner = make_fake_runner()
        with (
            StudioApplication(base_dir=tmp_path, downloader_runner=runner) as app,
            patch("app.media.download.probe_media", return_value=dummy_media_info),
            patch("app.studio.ingest.probe_media", return_value=dummy_media_info),
            patch("app.studio.application.run_studio_job") as mock_run_job,
        ):
            mock_run_job.return_value = tmp_path / "old_out.mp4"
            report = app.preview_rerun("old_job", {"target_language": "es"}, base_dir=tmp_path)
            assert report["from_stage"] == "TRANSLATED"
            app.rerun_job_sync("old_job", {"target_language": "es"}, base_dir=tmp_path)
            # Old job re-run never calls downloader
            assert len(runner.calls) == 0

    def test_failed_download_leaves_clean_non_resumable_job_with_scrubbed_error(self, tmp_path: Path) -> None:
        leak_url = "https://sn-test.googlevideo.com/videoplayback?expire=9999&sig=SUPER_SECRET_TOKEN"
        raw_stderr = f"ERROR: yt-dlp failed downloading {leak_url}"
        failing_runner = make_fake_runner(fail=True, raw_error=raw_stderr)

        with StudioApplication(base_dir=tmp_path, downloader_runner=failing_runner) as app:
            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="fail_job",
                job_dir=tmp_path,
            )
            with pytest.raises(MediaDownloadError) as exc_info:
                app.run_job_sync(req)

            # Scrubbed in exception
            assert "sig=***" in str(exc_info.value)
            assert "SUPER_SECRET_TOKEN" not in str(exc_info.value)

            job_dir = tmp_path / "jobs" / "fail_job"
            manifest = v2manifest.load_manifest(job_dir)
            assert manifest.status == PipelineState.FAILED.value
            assert manifest.failed_stage == PipelineState.SOURCE_READY.value
            # Error in manifest is scrubbed
            assert manifest.error is not None
            assert "sig=***" in manifest.error
            assert "SUPER_SECRET_TOKEN" not in manifest.error
            # Completed stages must be empty
            assert manifest.completed_stages == []

            # Partial file must not exist
            target_path = tmp_path / "uploads" / "fail_job.mp4"
            assert not target_path.exists()
            assert len(list((tmp_path / "uploads").glob(".tmp_dl_*"))) == 0

            # Attempting to resume fails immediately because source media is missing
            req_resume = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="fail_job",
                resume=True,
                job_dir=tmp_path,
            )
            with pytest.raises(InputMediaError):
                app.run_job_sync(req_resume)

    def test_cancelled_download_leaves_clean_non_resumable_job(self, tmp_path: Path) -> None:
        def cancelling_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "partial.part").write_bytes(b"part data")
            raise JobCancelledError("Subprocess aborted by job cancellation")

        with StudioApplication(base_dir=tmp_path, downloader_runner=cancelling_runner) as app:
            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="cancel_job",
                job_dir=tmp_path,
            )
            with pytest.raises(JobCancelledError):
                app.run_job_sync(req)

            job_dir = tmp_path / "jobs" / "cancel_job"
            manifest = v2manifest.load_manifest(job_dir)
            assert manifest.status == "CANCELLED"
            assert "cancelled by user" in manifest.error.lower()
            assert manifest.completed_stages == []

            # Partial file must not exist
            target_path = tmp_path / "uploads" / "cancel_job.mp4"
            assert not target_path.exists()
            assert len(list((tmp_path / "uploads").glob(".tmp_dl_*"))) == 0

            # Attempting to resume fails immediately because source media is missing
            req_resume = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="cancel_job",
                resume=True,
                job_dir=tmp_path,
            )
            with pytest.raises(InputMediaError):
                app.run_job_sync(req_resume)

    def test_timed_out_download_leaves_clean_non_resumable_job(self, tmp_path: Path) -> None:
        def timeout_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "partial.part").write_bytes(b"part data")
            raise subprocess.TimeoutExpired(
                cmd,
                10.0,
                output="",
                stderr="Downloading stream timed out after 10s: https://video.googlevideo.com/videoplayback?token=leak",
            )

        with StudioApplication(base_dir=tmp_path, downloader_runner=timeout_runner) as app:
            req = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="timeout_job",
                job_dir=tmp_path,
            )
            with pytest.raises(MediaDownloadError) as exc_info:
                app.run_job_sync(req)

            assert "token=***" in str(exc_info.value)
            assert "leak" not in str(exc_info.value)

            job_dir = tmp_path / "jobs" / "timeout_job"
            manifest = v2manifest.load_manifest(job_dir)
            assert manifest.status == PipelineState.FAILED.value
            assert manifest.failed_stage == PipelineState.SOURCE_READY.value
            assert manifest.completed_stages == []
            assert "token=***" in manifest.error
            assert "leak" not in manifest.error

            # Partial file must not exist
            target_path = tmp_path / "uploads" / "timeout_job.mp4"
            assert not target_path.exists()
            assert len(list((tmp_path / "uploads").glob(".tmp_dl_*"))) == 0

            # Attempting to resume fails immediately because source media is missing
            req_resume = StudioJobRequest(
                source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                job_id="timeout_job",
                resume=True,
                job_dir=tmp_path,
            )
            with pytest.raises(InputMediaError):
                app.run_job_sync(req_resume)
