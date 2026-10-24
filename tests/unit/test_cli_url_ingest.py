"""Unit tests for CLI --url ingestion support, argument validation, and error exit codes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.cli import build_parser, main
from app.errors import MediaDownloadError, UrlValidationError, YtDlpNotFoundError
from app.progress import ExitCode


class TestCliUrlParsingAndValidation:
    """Test argument parser behavior and validation rules for --url."""

    def test_parser_parses_url_and_output(self):
        parser = build_parser()
        args = parser.parse_args(["--url", "https://www.youtube.com/watch?v=abc12345", "--output", "dubbed.mp4"])
        assert args.url == "https://www.youtube.com/watch?v=abc12345"
        assert args.output == Path("dubbed.mp4")
        assert args.input is None

    def test_parser_parses_cookies_flags(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "--url",
                "https://www.youtube.com/watch?v=abc12345",
                "--output",
                "dubbed.mp4",
                "--cookies",
                "my_cookies.txt",
                "--cookies-from-browser",
                "chrome",
            ]
        )
        assert args.cookies == "my_cookies.txt"
        assert args.cookies_from_browser == "chrome"

    def test_mutually_exclusive_with_input(self, monkeypatch):
        test_args = ["app.cli", "--input", "in.mp4", "--url", "https://example.com/v.mp4", "--output", "out.mp4"]
        monkeypatch.setattr("sys.argv", test_args)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_requires_output(self, monkeypatch):
        test_args = ["app.cli", "--url", "https://example.com/v.mp4"]
        monkeypatch.setattr("sys.argv", test_args)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_rejected_with_rerun(self, monkeypatch):
        test_args = ["app.cli", "--rerun", "job-123", "--url", "https://example.com/v.mp4"]
        monkeypatch.setattr("sys.argv", test_args)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_rejected_with_duplicate(self, monkeypatch):
        test_args = ["app.cli", "--duplicate", "job-123", "--url", "https://example.com/v.mp4"]
        monkeypatch.setattr("sys.argv", test_args)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2

    def test_requires_either_input_or_url(self, monkeypatch):
        test_args = ["app.cli", "--output", "dubbed.mp4"]
        monkeypatch.setattr("sys.argv", test_args)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2


@pytest.fixture
def mock_config():
    cfg = MagicMock()
    cfg.log_level = "INFO"
    cfg.source_language = "auto"
    cfg.target_language = "fa"
    cfg.google_api_keys = ["mock-key"]
    cfg.context = "auto"
    cfg.vocal_removal = "auto"
    cfg.mute_speech = False
    cfg.translation_model = "gemini-3.8-flash"
    cfg.transcribe_model = "gemini-3.5-transcribe"
    cfg.tts_model = "gemini-3.1-flash-tts-preview"
    cfg.repair_model = "gemini-3.5-flash-lite"
    return cfg


class TestCliUrlExecutionAndExitCodes:
    """Test CLI execution delegating through StudioApplication and exit code mappings."""

    def test_cli_calls_studio_application_run_job_sync(self, monkeypatch, tmp_path, mock_config):
        out_file = tmp_path / "dubbed.mp4"
        test_args = [
            "app.cli",
            "--url",
            "https://example.com/watch?v=abcdef123",
            "--output",
            str(out_file),
        ]
        monkeypatch.setattr("sys.argv", test_args)

        mock_app_instance = MagicMock()
        mock_app_instance.run_job_sync.return_value = out_file

        with (
            patch("app.cli.load_config", return_value=mock_config),
            patch("app.cli.find_ffmpeg", return_value="ffmpeg"),
            patch("app.cli.find_ffprobe", return_value="ffprobe"),
            patch("app.studio.application.StudioApplication") as mock_app_class,
        ):
            mock_app_class.return_value.__enter__.return_value = mock_app_instance
            with pytest.raises(SystemExit) as exc:
                main()

            assert exc.value.code == ExitCode.SUCCESS
            mock_app_instance.run_job_sync.assert_called_once()
            req = mock_app_instance.run_job_sync.call_args[0][0]
            assert req.source_url == "https://example.com/watch?v=abcdef123"
            assert req.output_path == out_file
            assert req.input_path is None

    def test_invalid_url_exits_with_input_error(self, monkeypatch, tmp_path, capsys, mock_config):
        test_args = ["app.cli", "--url", "http://localhost/video.mp4", "--output", str(tmp_path / "out.mp4")]
        monkeypatch.setattr("sys.argv", test_args)

        mock_app_instance = MagicMock()
        mock_app_instance.run_job_sync.side_effect = UrlValidationError("Rejected host: localhost")

        with (
            patch("app.cli.load_config", return_value=mock_config),
            patch("app.cli.find_ffmpeg", return_value="ffmpeg"),
            patch("app.cli.find_ffprobe", return_value="ffprobe"),
            patch("app.studio.application.StudioApplication") as mock_app_class,
        ):
            mock_app_class.return_value.__enter__.return_value = mock_app_instance
            with pytest.raises(SystemExit) as exc:
                main()

            assert exc.value.code == ExitCode.INPUT_ERROR
            captured = capsys.readouterr()
            assert "Input error:" in captured.err
            assert "Rejected host: localhost" in captured.err

    def test_missing_ytdlp_exits_with_input_error(self, monkeypatch, tmp_path, capsys, mock_config):
        test_args = ["app.cli", "--url", "https://example.com/video.mp4", "--output", str(tmp_path / "out.mp4")]
        monkeypatch.setattr("sys.argv", test_args)

        mock_app_instance = MagicMock()
        mock_app_instance.run_job_sync.side_effect = YtDlpNotFoundError("yt-dlp not found on PATH")

        with (
            patch("app.cli.load_config", return_value=mock_config),
            patch("app.cli.find_ffmpeg", return_value="ffmpeg"),
            patch("app.cli.find_ffprobe", return_value="ffprobe"),
            patch("app.studio.application.StudioApplication") as mock_app_class,
        ):
            mock_app_class.return_value.__enter__.return_value = mock_app_instance
            with pytest.raises(SystemExit) as exc:
                main()

            assert exc.value.code == ExitCode.INPUT_ERROR
            captured = capsys.readouterr()
            assert "Input error:" in captured.err
            assert "yt-dlp not found on PATH" in captured.err

    def test_failed_download_exits_with_internal_error(self, monkeypatch, tmp_path, capsys, mock_config):
        test_args = ["app.cli", "--url", "https://example.com/video.mp4", "--output", str(tmp_path / "out.mp4")]
        monkeypatch.setattr("sys.argv", test_args)

        mock_app_instance = MagicMock()
        mock_app_instance.run_job_sync.side_effect = MediaDownloadError("yt-dlp failed with returncode 1")

        with (
            patch("app.cli.load_config", return_value=mock_config),
            patch("app.cli.find_ffmpeg", return_value="ffmpeg"),
            patch("app.cli.find_ffprobe", return_value="ffprobe"),
            patch("app.studio.application.StudioApplication") as mock_app_class,
        ):
            mock_app_class.return_value.__enter__.return_value = mock_app_instance
            with pytest.raises(SystemExit) as exc:
                main()

            assert exc.value.code == ExitCode.INTERNAL_ERROR
            captured = capsys.readouterr()
            assert "Download error:" in captured.err
            assert "yt-dlp failed with returncode 1" in captured.err
