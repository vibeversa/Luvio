from pathlib import Path
from unittest.mock import patch

import pytest

from app.errors import FFmpegNotFoundError, InputMediaError, ProbeError
from app.ffmpeg import find_ffmpeg, find_ffprobe, probe_media, require_audio
from app.models import MediaInfo


class TestFFmpegDiscovery:
    def test_ffmpeg_found(self):
        with patch("app.ffmpeg.shutil.which", return_value="/usr/bin/ffmpeg"):
            result = find_ffmpeg()
            assert result == Path("/usr/bin/ffmpeg")

    def test_ffmpeg_missing(self):
        with patch("app.ffmpeg.shutil.which", return_value=None):
            with pytest.raises(FFmpegNotFoundError):
                find_ffmpeg()

    def test_ffprobe_found(self):
        with patch("app.ffmpeg.shutil.which", return_value="/usr/bin/ffprobe"):
            result = find_ffprobe()
            assert result == Path("/usr/bin/ffprobe")

    def test_ffprobe_missing(self):
        with patch("app.ffmpeg.shutil.which", return_value=None):
            with pytest.raises(FFmpegNotFoundError):
                find_ffprobe()


class TestMediaProbe:
    def test_input_missing(self):
        fake_path = Path("/nonexistent/file.mp4")
        with patch.object(Path, "exists", return_value=False):
            with pytest.raises(InputMediaError):
                probe_media(fake_path)

    def test_valid_media_json(self):
        fake_path = Path("/fake/file.mp4")
        with patch.object(Path, "exists", return_value=True):
            with patch("app.ffmpeg.find_ffprobe", return_value=Path("/usr/bin/ffprobe")):
                with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                    mock_run.return_value.returncode = 0
                    mock_run.return_value.stdout = """{"format": {"duration": "123.45"}, "streams": [{"codec_type": "video", "codec_name": "h264"}, {"codec_type": "audio", "codec_name": "aac", "sample_rate": "44100", "channels": "2"}]}"""
                    result = probe_media(fake_path)
                    assert result.duration_seconds == 123.45
                    assert result.has_video is True
                    assert result.has_audio is True

    def test_no_audio_stream(self):
        fake_path = Path("/fake/file.mp4")
        with patch.object(Path, "exists", return_value=True):
            with patch("app.ffmpeg.find_ffprobe", return_value=Path("/usr/bin/ffprobe")):
                with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                    mock_run.return_value.returncode = 0
                    mock_run.return_value.stdout = (
                        '{"format": {"duration": "123.45"}, "streams": [{"codec_type": "video", "codec_name": "h264"}]}'
                    )
                    result = probe_media(fake_path)
                    assert result.has_audio is False

    def test_invalid_json(self):
        fake_path = Path("/fake/file.mp4")
        with patch.object(Path, "exists", return_value=True):
            with patch("app.ffmpeg.find_ffprobe", return_value=Path("/usr/bin/ffprobe")):
                with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                    mock_run.return_value.returncode = 0
                    mock_run.return_value.stdout = "{ invalid json }"
                    with pytest.raises(ProbeError):
                        probe_media(fake_path)

    def test_nonzero_ffprobe_exit(self):
        fake_path = Path("/fake/file.mp4")
        with patch.object(Path, "exists", return_value=True):
            with patch("app.ffmpeg.find_ffprobe", return_value=Path("/usr/bin/ffprobe")):
                with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                    mock_run.return_value.returncode = 1
                    mock_run.return_value.stderr = "Some error"
                    with pytest.raises(ProbeError):
                        probe_media(fake_path)

    def test_duration_parsing(self):
        fake_path = Path("/fake/file.mp4")
        with patch.object(Path, "exists", return_value=True):
            with patch("app.ffmpeg.find_ffprobe", return_value=Path("/usr/bin/ffprobe")):
                with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                    mock_run.return_value.returncode = 0
                    mock_run.return_value.stdout = '{"format": {"duration": "100"}, "streams": []}'
                    result = probe_media(fake_path)
                    assert result.duration_seconds == 100.0


class TestRequireAudio:
    def test_require_audio_with_audio(self):
        media_info = MediaInfo(
            duration_seconds=10.0,
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            audio_sample_rate=44100,
            audio_channels=2,
        )
        require_audio(media_info)

    def test_require_audio_without_audio(self):
        media_info = MediaInfo(
            duration_seconds=10.0,
            has_video=True,
            has_audio=False,
            video_codec="h264",
            audio_codec=None,
            audio_sample_rate=None,
            audio_channels=None,
        )
        with pytest.raises(InputMediaError):
            require_audio(media_info)
