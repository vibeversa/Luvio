"""Unit tests for vocal separation module."""

from pathlib import Path

from app.media.separation import (
    DemucsVocalSeparator,
    PassThroughVocalSeparator,
    get_vocal_separator,
)


def test_passthrough_separator(tmp_path: Path):
    sep = PassThroughVocalSeparator()
    assert sep.is_available() is True
    res = sep.separate(tmp_path / "audio.wav", tmp_path / "out")
    assert res.success is False
    assert res.method == "passthrough"


def test_get_vocal_separator():
    none_sep = get_vocal_separator("none")
    assert isinstance(none_sep, PassThroughVocalSeparator)

    auto_sep = get_vocal_separator("auto")
    assert hasattr(auto_sep, "is_available")


def test_demucs_cached_file(tmp_path: Path):
    in_wav = tmp_path / "in.wav"
    in_wav.write_bytes(b"RIFF dummy")

    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cached_bg = out_dir / "no_vocals.wav"
    cached_bg.write_bytes(b"RIFF cached bg")

    sep = DemucsVocalSeparator()
    res = sep.separate(in_wav, out_dir)
    assert res.success is True
    assert res.method == "demucs_cached"
    assert res.background_path == cached_bg
