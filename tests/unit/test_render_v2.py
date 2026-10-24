"""Phase 6 tests: final render gates + real mux end-to-end."""

from __future__ import annotations

import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from app.errors import MuxError
from app.media.render import (
    audio_language_tag,
    final_output_path,
    metadata_args,
    render_final,
    wav_peak,
)
from app.models import MediaInfo
from app.quality.checks import check_final_audio, check_final_video

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


def _info(**kw) -> MediaInfo:
    base = {
        "duration_seconds": 10.0,
        "has_video": True,
        "has_audio": True,
        "audio_sample_rate": 44100,
    }
    base.update(kw)
    return MediaInfo(**base)


def test_language_tags():
    assert audio_language_tag("fa") == "fas"
    assert audio_language_tag("fa-IR") == "fas"
    assert audio_language_tag("en-US") == "eng"
    assert audio_language_tag("deu") == "deu"
    assert audio_language_tag("xx-unknown") is None
    assert audio_language_tag(None) is None
    assert audio_language_tag("") is None


def test_metadata_args():
    assert metadata_args() == []
    assert metadata_args(title="Dub") == ["-metadata", "title=Dub"]
    assert metadata_args(audio_language="fa") == ["-metadata:s:a:0", "language=fas"]
    assert len(metadata_args(title="T", audio_language="en")) == 4


def test_final_output_path(tmp_path: Path):
    assert final_output_path(tmp_path) == tmp_path / "output" / "final.mp4"


def test_check_final_audio():
    assert check_final_audio(_info(), peak=5000) == []
    assert "missing audio stream" in check_final_audio(_info(has_audio=False))
    assert "invalid sample rate" in check_final_audio(_info(audio_sample_rate=0))
    assert "silent audio" in check_final_audio(_info(), peak=5)
    assert "clipping" in check_final_audio(_info(), peak=32767)
    assert check_final_audio(_info()) == []  # peak optional


def test_check_final_video():
    assert check_final_video(_info(), _info(duration_seconds=10.2)) == []
    issues = check_final_video(_info(), _info(has_video=False))
    assert "missing video stream" in issues
    issues = check_final_video(_info(), _info(duration_seconds=15.0))
    assert any("duration mismatch" in i for i in issues)


def _const_wav(path: Path, seconds: float, value: int, rate: int = 24000) -> Path:
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n}h", *[value] * n))
    return path


def test_wav_peak(tmp_path: Path):
    assert wav_peak(_const_wav(tmp_path / "a.wav", 0.1, 7000)) == 7000


@needs_ffmpeg
def test_render_end_to_end(tmp_path: Path):
    assert FFMPEG is not None
    src = tmp_path / "source.mp4"
    r = subprocess.run(
        [
            FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(src),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    mixed = _const_wav(tmp_path / "mixed.wav", 2.0, 5000)
    out = render_final(
        Path(FFMPEG),
        src,
        mixed,
        final_output_path(tmp_path),
        title="Test Dub",
        audio_language="fa",
    )
    assert out.exists() and out.stat().st_size > 0
    from app.ffmpeg import probe_media

    info = probe_media(out)
    assert info.has_video and info.has_audio
    assert abs(info.duration_seconds - 2.0) < 1.0


@needs_ffmpeg
def test_render_rejects_silent_mix(tmp_path: Path):
    assert FFMPEG is not None
    src = tmp_path / "source.mp4"
    r = subprocess.run(
        [
            FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=mono:sample_rate=44100",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(src),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    silent = _const_wav(tmp_path / "silent.wav", 1.0, 0)
    with pytest.raises(MuxError, match="silent audio"):
        render_final(Path(FFMPEG), src, silent, tmp_path / "out.mp4")
    assert not (tmp_path / "out.mp4").exists()
