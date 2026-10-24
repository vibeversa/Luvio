import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.errors import InputMediaError, MuxError
from app.ffmpeg import mux_video_and_audio, verify_output_media
from app.models import MediaInfo


def _media(duration: float) -> MediaInfo:
    return MediaInfo(
        duration_seconds=duration,
        has_video=True,
        has_audio=True,
        video_codec="h264",
        audio_codec="aac",
        audio_sample_rate=44100,
        audio_channels=2,
    )


class TestMuxVideoAndAudio:
    def test_command_includes_video_copy(self):
        # Audio not longer than video (+0.25s margin not exceeded) -> stream copy.
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + ".tmp")
            temp_output.touch()  # Create temp file so atomic_replace works
            with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                mock_run.return_value = Mock(returncode=0)
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(10.0), _media(10.0)]):
                    mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)
                called_args = mock_run.call_args[0][0]
                assert "-c:v" in called_args
                assert "copy" in called_args

    def test_command_includes_AAC_audio(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + ".tmp")
            temp_output.touch()  # Create temp file so atomic_replace works
            with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                mock_run.return_value = Mock(returncode=0)
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(10.0), _media(10.0)]):
                    mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)
                called_args = mock_run.call_args[0][0]
                assert "-c:a" in called_args
                assert "aac" in called_args

    def test_long_audio_pads_video_with_reencode(self):
        # Audio 5s longer than video -> tpad filter + libx264 re-encode.
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + ".tmp")
            temp_output.touch()
            with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                mock_run.return_value = Mock(returncode=0)
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(15.0), _media(15.0)]):
                    mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)
                called_args = mock_run.call_args[0][0]
                assert "libx264" in called_args
                assert any(str(a).startswith("tpad=") for a in called_args)

    def test_input_equals_output_rejected(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            input_video.touch()
            dubbed_audio.touch()
            with pytest.raises(InputMediaError):
                mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, input_video)

    def test_FFmpeg_failure_raises_MuxError(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            with patch("app.ffmpeg.SubprocessManager.run_tracked") as mock_run:
                mock_run.return_value = Mock(returncode=1, stderr="error")
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(10.0)]):
                    with pytest.raises(MuxError):
                        mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)

    def test_stream_copy_codec_incompatibility_retries_with_libx264(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            temp_output = output.with_suffix(output.suffix + ".tmp")
            temp_output.touch()
            with patch("app.ffmpeg._run_ffmpeg") as mock_run:
                mock_run.side_effect = [
                    MuxError("FFmpeg mux failed: codec not currently supported in container"),
                    None,
                ]
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(10.0), _media(10.0)]):
                    mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)

                assert mock_run.call_count == 2
                first_argv = mock_run.call_args_list[0][0][0]
                second_argv = mock_run.call_args_list[1][0][0]

                copy_idx = first_argv.index("-c:v")
                assert first_argv[copy_idx : copy_idx + 2] == ["-c:v", "copy"]

                reencode_idx = second_argv.index("-c:v")
                assert second_argv[reencode_idx : reencode_idx + 6] == [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                ]

                assert first_argv[:copy_idx] == second_argv[:reencode_idx]
                assert first_argv[copy_idx + 2 :] == second_argv[reencode_idx + 6 :]

    def test_non_codec_mux_error_is_reraised_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_video = tmp_path / "input.mp4"
            dubbed_audio = tmp_path / "audio.wav"
            output = tmp_path / "output.mp4"
            input_video.touch()
            dubbed_audio.touch()
            with patch("app.ffmpeg._run_ffmpeg") as mock_run:
                mock_run.side_effect = MuxError("Permission denied")
                with patch("app.ffmpeg.probe_media", side_effect=[_media(10.0), _media(10.0)]):
                    with pytest.raises(MuxError, match="Permission denied"):
                        mux_video_and_audio(Path("/fake/ffmpeg"), input_video, dubbed_audio, output)

                assert mock_run.call_count == 1


class TestVerifyOutputMedia:
    def test_detects_missing_video(self):
        from app.models import MediaInfo

        mock_info = MediaInfo(
            duration_seconds=30.0,
            has_video=False,
            has_audio=True,
            video_codec=None,
            audio_codec="aac",
            audio_sample_rate=44100,
            audio_channels=2,
        )
        with patch("app.ffmpeg.probe_media", return_value=mock_info):
            with pytest.raises(MuxError):
                verify_output_media(Path("/fake/output.mp4"))

    def test_detects_missing_audio(self):
        from app.models import MediaInfo

        mock_info = MediaInfo(
            duration_seconds=30.0,
            has_video=True,
            has_audio=False,
            video_codec="h264",
            audio_codec=None,
            audio_sample_rate=None,
            audio_channels=None,
        )
        with patch("app.ffmpeg.probe_media", return_value=mock_info):
            with pytest.raises(MuxError):
                verify_output_media(Path("/fake/output.mp4"))
