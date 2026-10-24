"""Unit tests for app.media.download (yt-dlp downloader, URL validation, and output scrubbing).

Runs offline with no real yt-dlp and no network access.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.errors import MediaDownloadError, ProbeError, UrlValidationError, YtDlpNotFoundError
from app.ffmpeg import MediaInfo
from app.media.download import (
    build_ytdlp_command,
    download_media_url,
    find_ytdlp,
    redact_url,
    scrub_text,
    validate_source_url,
)
from app.util.process_manager import CancellationToken, JobCancelledError


class TestUrlValidation:
    """URL validation rules and SSRF protections."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://example.com/video.mp4", "http://example.com/video.mp4"),
            ("https://example.com/video.mp4", "https://example.com/video.mp4"),
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            ("https://www.youtube.com/watch?v=dQw4w9WgXcQ#t=10", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            ("https://vimeo.com/123456789", "https://vimeo.com/123456789"),
            ("HTTP://EXAMPLE.COM/PATH", "http://EXAMPLE.COM/PATH"),
            (
                "https://sub.domain.example.co.uk/path/file.mp4?a=1&b=2",
                "https://sub.domain.example.co.uk/path/file.mp4?a=1&b=2",
            ),
        ],
    )
    def test_valid_urls(self, url: str, expected: str) -> None:
        assert validate_source_url(url) == expected

    @pytest.mark.parametrize(
        "invalid_url",
        [
            "",
            "   ",
            "file:///etc/passwd",
            "ftp://example.com/file.mp4",
            "javascript:alert(1)",
            "data:text/html,test",
            "http://",
            "https://",
            "http://?query=only",
            "https://exam ple.com/video.mp4",
            "https://example.com/video .mp4",
            "https://example.com/video\x00.mp4",
            "https://example.com/video\t.mp4",
            "https://example.com/video\n.mp4",
            "-https://example.com/video.mp4",
            "--option-injection",
            "https://user:pass@example.com/video.mp4",
            "https://user@example.com/video.mp4",
            "http://localhost/video.mp4",
            "http://localhost:8080/video.mp4",
            "http://foo.localhost/video.mp4",
            "http://127.0.0.1/video.mp4",
            "http://127.0.0.1:8765/api",
            "http://[::1]/video.mp4",
            "http://10.0.0.1/video.mp4",
            "http://10.254.0.1:8000/video.mp4",
            "http://192.168.1.1/video.mp4",
            "http://169.254.169.254/latest/meta-data/",
            "http://0.0.0.0/video.mp4",
            "http://[::]/video.mp4",
            "https://" + ("a" * 2050) + ".com/video.mp4",
            "http://2130706433/",  # decimal representation of 127.0.0.1
        ],
    )
    def test_rejected_urls(self, invalid_url: str) -> None:
        with pytest.raises(UrlValidationError):
            validate_source_url(invalid_url)


class TestCommandBuilder:
    """Pure yt-dlp argv construction."""

    def test_build_ytdlp_command_structure(self, tmp_path: Path) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        binary = "C:\\tools\\yt-dlp.exe"
        cmd = build_ytdlp_command(binary, url, tmp_path)

        assert cmd[0] == binary
        assert "--ignore-config" in cmd
        assert "--no-playlist" in cmd
        assert "--merge-output-format" in cmd
        assert cmd[cmd.index("--merge-output-format") + 1] == "mp4"
        assert "-f" in cmd
        assert cmd[cmd.index("-f") + 1] == "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
        assert "--restrict-filenames" in cmd
        assert "-o" in cmd
        out_template = cmd[cmd.index("-o") + 1]
        assert str(tmp_path) in out_template

        # Critical ordering assertions: -- directly precedes URL, URL is final element
        assert cmd[-2] == "--"
        assert cmd[-1] == url

    def test_url_starting_with_dash_cannot_be_parsed_as_option(self, tmp_path: Path) -> None:
        # validate_source_url rejects it outright
        with pytest.raises(UrlValidationError):
            validate_source_url("--exec=whoami")

        # Even if passed directly to build_ytdlp_command, '--' ensures it is an argument, not an option
        cmd = build_ytdlp_command("yt-dlp", "--exec=whoami", tmp_path)
        assert cmd[-2] == "--"
        assert cmd[-1] == "--exec=whoami"

    def test_cookies_flag_added_when_cookies_file_exists(self, tmp_path: Path) -> None:
        cookie_file = tmp_path / "my_cookies.txt"
        cookie_file.write_text("# Netscape HTTP Cookie File", encoding="utf-8")
        cmd = build_ytdlp_command("yt-dlp", "https://example.com/video.mp4", tmp_path, cookies_path=cookie_file)
        assert "--cookies" in cmd
        assert cmd[cmd.index("--cookies") + 1] == str(cookie_file.resolve())
        assert cmd[-2] == "--"
        assert cmd[-1] == "https://example.com/video.mp4"

    def test_cookies_from_browser_flag_added(self, tmp_path: Path) -> None:
        cmd = build_ytdlp_command(
            "yt-dlp",
            "https://example.com/video.mp4",
            tmp_path,
            cookies_from_browser="chrome",
        )
        assert "--cookies-from-browser" in cmd
        assert cmd[cmd.index("--cookies-from-browser") + 1] == "chrome"
        assert cmd[-2] == "--"
        assert cmd[-1] == "https://example.com/video.mp4"

    def test_cookies_from_browser_env_used(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DUB_COOKIES_FROM_BROWSER", "firefox")
        cmd = build_ytdlp_command("yt-dlp", "https://example.com/video.mp4", tmp_path)
        assert "--cookies-from-browser" in cmd
        assert cmd[cmd.index("--cookies-from-browser") + 1] == "firefox"

    def test_js_runtimes_flag_added_when_node_found(self, tmp_path: Path) -> None:
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/node" if name == "node" else None):
            cmd = build_ytdlp_command("yt-dlp", "https://example.com/video.mp4", tmp_path)
            assert "--js-runtimes" in cmd
            assert cmd[cmd.index("--js-runtimes") + 1] == "node:/usr/bin/node"
            assert "--remote-components" in cmd
            assert cmd[cmd.index("--remote-components") + 1] == "ejs:github"
            assert cmd[-2] == "--"
            assert cmd[-1] == "https://example.com/video.mp4"

    def test_js_runtimes_flag_added_when_deno_found(self, tmp_path: Path) -> None:
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/deno" if name == "deno" else None):
            cmd = build_ytdlp_command("yt-dlp", "https://example.com/video.mp4", tmp_path)
            assert "--js-runtimes" in cmd
            assert cmd[cmd.index("--js-runtimes") + 1] == "deno:/usr/bin/deno"
            assert "--remote-components" in cmd
            assert cmd[cmd.index("--remote-components") + 1] == "ejs:github"
            assert cmd[-2] == "--"
            assert cmd[-1] == "https://example.com/video.mp4"


class TestScrubbingHelpers:
    """URL and stderr redacting helpers."""

    def test_redact_url_preserves_v_masks_others(self) -> None:
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&auth_token=secret123&expires=999"
        redacted = redact_url(url)
        assert "v=dQw4w9WgXcQ" in redacted
        assert "auth_token=***" in redacted
        assert "expires=***" in redacted
        assert "secret123" not in redacted
        assert "999" not in redacted

    def test_redact_url_signed_cdn(self) -> None:
        url = "https://sn-123.googlevideo.com/videoplayback?sig=abc456&expire=12345"
        redacted = redact_url(url)
        assert "sig=***" in redacted
        assert "expire=***" in redacted
        assert "abc456" not in redacted

    def test_redact_url_no_query(self) -> None:
        url = "https://example.com/path/video.mp4"
        assert redact_url(url) == url

    def test_scrub_text_in_stderr(self) -> None:
        stderr_input = (
            "ERROR: [youtube] dQw4w9WgXcQ: Failed to download stream: "
            "https://sn-123.googlevideo.com/videoplayback?expire=123&sig=abc456. "
            "Please check https://www.youtube.com/watch?v=dQw4w9WgXcQ&token=secret_tok!"
        )
        scrubbed = scrub_text(stderr_input)
        assert "expire=***" in scrubbed
        assert "sig=***" in scrubbed
        assert "v=dQw4w9WgXcQ" in scrubbed
        assert "token=***" in scrubbed
        assert "abc456" not in scrubbed
        assert "secret_tok" not in scrubbed
        # Trailing sentence punctuation preserved
        assert scrubbed.endswith("token=***!")

    def test_scrub_text_without_urls_unchanged(self) -> None:
        raw = "Regular error message without any URLs: File not found (exit code 1)."
        assert scrub_text(raw) == raw


class TestFindYtDlp:
    """find_ytdlp behavior."""

    def test_find_ytdlp_found(self) -> None:
        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            path = find_ytdlp()
            assert path == Path("C:\\bin\\yt-dlp.exe")

    def test_find_ytdlp_missing_raises_dedicated_error(self) -> None:
        with patch("shutil.which", return_value=None):
            with pytest.raises(YtDlpNotFoundError) as exc_info:
                find_ytdlp()
            assert "yt-dlp not found on PATH" in str(exc_info.value)


class TestDownloadMediaUrl:
    """download_media_url orchestration, error handling, and cleanups."""

    @pytest.fixture
    def dummy_media_info(self) -> MediaInfo:
        return MediaInfo(
            duration_seconds=120.0,
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            audio_sample_rate=44100,
            audio_channels=2,
        )

    def test_missing_binary_raises_clear_error_without_running(self, tmp_path: Path) -> None:
        runner = MagicMock()
        with patch("shutil.which", return_value=None):
            with pytest.raises(YtDlpNotFoundError):
                download_media_url("https://example.com/video.mp4", tmp_path, runner=runner)
        runner.assert_not_called()

    def test_url_validation_failure_does_not_invoke_runner(self, tmp_path: Path) -> None:
        runner = MagicMock()
        with pytest.raises(UrlValidationError):
            download_media_url("http://127.0.0.1/video.mp4", tmp_path, runner=runner)
        runner.assert_not_called()

    def test_successful_download_moves_file_and_cleans_workdir(
        self, tmp_path: Path, dummy_media_info: MediaInfo
    ) -> None:
        target_file = tmp_path / "uploads" / "my_job.mp4"

        def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            # Simulate yt-dlp creating one file in the work_dir
            out_idx = cmd.index("-o")
            template = cmd[out_idx + 1]
            work_dir = Path(template).parent
            created = work_dir / "downloaded_video.mp4"
            created.write_bytes(b"dummy mp4 content")
            return subprocess.CompletedProcess(cmd, 0, stdout="Downloaded", stderr="")

        with (
            patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"),
            patch("app.media.download.probe_media", return_value=dummy_media_info) as mock_probe,
        ):
            final_path = download_media_url(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                target_file,
                runner=fake_runner,
            )

        assert final_path == target_file
        assert target_file.exists()
        assert target_file.read_bytes() == b"dummy mp4 content"
        mock_probe.assert_called_once()
        # Verify no .tmp_dl_* directories left in parent
        tmp_dirs = list(target_file.parent.glob(".tmp_dl_*"))
        assert len(tmp_dirs) == 0

    def test_nonzero_exit_raises_media_download_error_with_scrubbed_stderr(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "fail.mp4"

        def failing_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raw_err = "ERROR: Failed fetching https://sn-test.googlevideo.com/videoplayback?expire=123&token=secret"
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=raw_err)

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    runner=failing_runner,
                )
            assert "token=***" in str(exc_info.value)
            assert "secret" not in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_bot_verification_error_includes_actionable_guidance(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "bot_fail.mp4"

        def bot_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raw_err = "ERROR: [youtube] CscI8qAW7tM: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication."
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=raw_err)

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/shorts/CscI8qAW7tM",
                    target_file,
                    runner=bot_runner,
                )
            msg = str(exc_info.value)
            assert "YouTube Bot Verification" in msg
            assert "cookies.txt" in msg
            assert not target_file.exists()

    def test_no_output_file_cleans_up_and_errors(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "nofile.mp4"

        def empty_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout="No files produced", stderr="")

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    runner=empty_runner,
                )
            assert "produced no media file" in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_multiple_output_files_cleans_up_and_errors(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "multi.mp4"

        def multi_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "part1.mp4").write_bytes(b"1")
            (work_dir / "part2.mp4").write_bytes(b"2")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    runner=multi_runner,
                )
            assert "multiple files" in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_probe_media_failure_cleans_up_and_errors(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "badprobe.mp4"

        def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "corrupted.mp4").write_bytes(b"corrupt header")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"),
            patch(
                "app.media.download.probe_media", side_effect=ProbeError("Invalid NAL unit in https://bad.url?sig=abc")
            ),
        ):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    runner=fake_runner,
                )
            assert "probe validation" in str(exc_info.value)
            assert "sig=***" in str(exc_info.value)
            assert "abc" not in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_cancellation_cleans_up_workdir_and_propagates(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "cancel.mp4"
        token = CancellationToken()

        def cancelling_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "partial.part").write_bytes(b"part data")
            raise JobCancelledError("Subprocess aborted by job cancellation")

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(JobCancelledError):
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    cancel_token=token,
                    runner=cancelling_runner,
                )
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_timeout_and_job_id_passed_to_runner(self, tmp_path: Path, dummy_media_info: MediaInfo) -> None:
        target_file = tmp_path / "uploads" / "timeout_test.mp4"
        runner = MagicMock()
        token = CancellationToken()

        def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "done.mp4").write_bytes(b"data")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        runner.side_effect = fake_runner

        with (
            patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"),
            patch("app.media.download.probe_media", return_value=dummy_media_info),
        ):
            download_media_url(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                target_file,
                job_id="job-42",
                cancel_token=token,
                timeout=123.4,
                runner=runner,
            )

        runner.assert_called_once()
        kwargs = runner.call_args[1]
        assert kwargs["job_id"] == "job-42"
        assert kwargs["cancel_token"] == token
        assert kwargs["timeout"] == 123.4

    def test_timeout_expired_cleans_up_workdir_and_raises_scrubbed_download_error(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "timeout_fail.mp4"

        def timing_out_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "partial.part").write_bytes(b"part data")
            raise subprocess.TimeoutExpired(
                cmd,
                15.0,
                output="",
                stderr="Downloading https://sn-test.googlevideo.com/videoplayback?expire=123&token=secret_val timed out",
            )

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    timeout=15.0,
                    runner=timing_out_runner,
                )
            assert "timed out after 15.0s" in str(exc_info.value)
            assert "token=***" in str(exc_info.value)
            assert "secret_val" not in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0

    def test_called_process_error_cleans_up_workdir_and_raises_scrubbed_download_error(self, tmp_path: Path) -> None:
        target_file = tmp_path / "uploads" / "cpe_fail.mp4"

        def cpe_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            work_dir = Path(cmd[cmd.index("-o") + 1]).parent
            (work_dir / "partial.part").write_bytes(b"part data")
            raise subprocess.CalledProcessError(
                1,
                cmd,
                output="",
                stderr="ERROR: stream https://sn-test.googlevideo.com/videoplayback?token=leak456 unavailable",
            )

        with patch("shutil.which", return_value="C:\\bin\\yt-dlp.exe"):
            with pytest.raises(MediaDownloadError) as exc_info:
                download_media_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    target_file,
                    runner=cpe_runner,
                )
            assert "failed with exit code 1" in str(exc_info.value)
            assert "token=***" in str(exc_info.value)
            assert "leak456" not in str(exc_info.value)
            assert not target_file.exists()
            assert len(list(target_file.parent.glob(".tmp_dl_*"))) == 0
