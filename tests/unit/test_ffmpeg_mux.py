import pytest
import tempfile
from unittest.mock import patch, Mock
from pathlib import Path
from app.ffmpeg import mux_video_and_audio, verify_output_media, atomic_replace
from app.errors import InputMediaError, MuxError


class TestMuxVideoAndAudio:
    def test_command_includes_video_copy(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + '.tmp')
            temp_output.touch()  # Create temp file so atomic_replace works
            with patch('subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)
                with patch('app.ffmpeg.probe_media'):
                    mux_video_and_audio(Path('/fake/ffmpeg'), input_video, dubbed_audio, output)
                called_args = mock_run.call_args[0][0]
                assert '-c:v' in called_args
                assert 'copy' in called_args

    def test_command_includes_AAC_audio(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + '.tmp')
            temp_output.touch()  # Create temp file so atomic_replace works
            with patch('subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=0)
                with patch('app.ffmpeg.probe_media'):
                    mux_video_and_audio(Path('/fake/ffmpeg'), input_video, dubbed_audio, output)
                called_args = mock_run.call_args[0][0]
                assert '-c:a' in called_args
                assert 'aac' in called_args

    def test_input_equals_output_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            input_video.touch()
            dubbed_audio.touch()
            with pytest.raises(InputMediaError):
                mux_video_and_audio(Path('/fake/ffmpeg'), input_video, dubbed_audio, input_video)

    def test_FFmpeg_failure_raises_MuxError(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            with patch('subprocess.run') as mock_run:
                mock_run.return_value = Mock(returncode=1, stderr="error")
                with pytest.raises(MuxError):
                    mux_video_and_audio(Path('/fake/ffmpeg'), input_video, dubbed_audio, output)


class TestVerifyOutputMedia:
    def test_detects_missing_video(self):
        from app.models import MediaInfo
        mock_info = MediaInfo(duration_seconds=30.0, has_video=False, has_audio=True, video_codec=None, audio_codec="aac", audio_sample_rate=44100, audio_channels=2)
        with patch('app.ffmpeg.probe_media', return_value=mock_info):
            with pytest.raises(MuxError):
                verify_output_media(Path("/fake/output.mp4"))

    def test_detects_missing_audio(self):
        from app.models import MediaInfo
        mock_info = MediaInfo(duration_seconds=30.0, has_video=True, has_audio=False, video_codec="h264", audio_codec=None, audio_sample_rate=None, audio_channels=None)
        with patch('app.ffmpeg.probe_media', return_value=mock_info):
            with pytest.raises(MuxError):
                verify_output_media(Path("/fake/output.mp4"))
