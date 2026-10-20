"""Offline codec test for mux_video_and_audio with WebM sources."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from app.errors import FFmpegNotFoundError, MuxError
from app.ffmpeg import find_ffmpeg, mux_video_and_audio, probe_media


def _check_ffmpeg_and_libvpx() -> Path:
    try:
        ffmpeg_path = find_ffmpeg()
    except FFmpegNotFoundError:
        pytest.skip("ffmpeg is not installed or available on PATH")

    proc = subprocess.run([str(ffmpeg_path), "-encoders"], capture_output=True, text=True)
    if proc.returncode != 0 or "libvpx" not in proc.stdout:
        pytest.skip("ffmpeg build lacks libvpx encoder support")

    return ffmpeg_path


# One-line comment: this pins current behavior for URL-ingested WebM sources.
@pytest.mark.xfail(
    strict=True,
    reason="FFmpeg MP4 container does not support VP8 stream-copy without transcoding",
    raises=MuxError,
)
def test_mux_video_and_audio_webm_vp8_copy() -> None:
    """Pins behavior when muxing VP8-encoded WebM into MP4 via stream copy."""
    ffmpeg_path = _check_ffmpeg_and_libvpx()

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        input_webm = tmp_path / "test_vp8.webm"
        dubbed_audio = tmp_path / "silent_audio.wav"
        output_mp4 = tmp_path / "output.mp4"

        # Generate tiny VP8-in-WebM (1s duration, 64x64, 10fps)
        cmd_v = [
            str(ffmpeg_path),
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=64x64:rate=10",
            "-c:v",
            "libvpx",
            "-f",
            "webm",
            str(input_webm),
        ]
        res_v = subprocess.run(cmd_v, capture_output=True, text=True)
        if res_v.returncode != 0:
            pytest.skip(f"Failed to generate VP8 test webm: {res_v.stderr}")

        # Generate silent audio (1s duration, mono, 48kHz, aac)
        cmd_a = [
            str(ffmpeg_path),
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=mono:sample_rate=48000",
            "-t",
            "1",
            "-c:a",
            "aac",
            str(dubbed_audio),
        ]
        res_a = subprocess.run(cmd_a, capture_output=True, text=True)
        if res_a.returncode != 0:
            pytest.skip(f"Failed to generate silent audio: {res_a.stderr}")

        # Call the real mux function with pad_seconds <= 0 (the -c:v copy branch).
        # Both video and audio are 1.0s, so raw_gap <= PAD_TOLERANCE_SECONDS (0.5s),
        # exercising the stream copy branch (-c:v copy).
        # Pins current behavior for URL-ingested WebM sources.
        mux_video_and_audio(ffmpeg_path, input_webm, dubbed_audio, output_mp4)

        # If ffmpeg accepts VP8-in-MP4, verify video stream in output
        info = probe_media(output_mp4)
        assert info.has_video is True
