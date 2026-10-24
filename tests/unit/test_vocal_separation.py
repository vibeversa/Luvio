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


def test_demucs_separate_run_tracked_success(tmp_path: Path):
    """DemucsVocalSeparator.separate() executes via SubprocessManager.run_tracked and succeeds."""
    import inspect
    import subprocess
    import sys
    from unittest.mock import patch

    from app.util.process_manager import SubprocessManager

    in_wav = tmp_path / "in.wav"
    in_wav.write_bytes(b"RIFF dummy")
    out_dir = tmp_path / "out"

    sep = DemucsVocalSeparator(model_name="htdemucs")
    valid_popen_args = set(inspect.signature(subprocess.Popen.__init__).parameters.keys())

    def fake_run_tracked(cmd, **kwargs):
        for kw in kwargs:
            if kw not in valid_popen_args:
                raise TypeError(f"Popen.__init__() got an unexpected keyword argument '{kw}'")
        stem_dir = out_dir / "demucs_out" / "htdemucs" / in_wav.stem
        stem_dir.mkdir(parents=True, exist_ok=True)
        (stem_dir / "no_vocals.wav").write_bytes(b"RIFF separated background")
        (stem_dir / "vocals.wav").write_bytes(b"RIFF separated vocals")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="Processed", stderr="")

    with (
        patch.object(sep, "is_available", return_value=True),
        patch.object(SubprocessManager, "run_tracked", side_effect=fake_run_tracked) as mock_run,
    ):
        res = sep.separate(in_wav, out_dir)

    assert mock_run.call_count == 1
    call_args, call_kwargs = mock_run.call_args
    cmd = call_args[0]
    assert cmd[0] == sys.executable
    assert cmd[1:3] == ["-m", "demucs"]
    assert "--two-stems=vocals" in cmd
    assert "-n" in cmd and cmd[cmd.index("-n") + 1] == "htdemucs"
    assert str(in_wav) in cmd
    assert "check" not in call_kwargs
    for kw in call_kwargs:
        assert kw in valid_popen_args, f"Invalid keyword argument passed: {kw}"

    assert res.success is True
    assert res.method == "demucs"
    assert res.background_path == out_dir / "no_vocals.wav"
    assert res.vocals_path == out_dir / "vocals.wav"
    assert res.background_path.exists()
    assert res.vocals_path.exists()


def test_demucs_separate_run_tracked_failure(tmp_path: Path):
    """DemucsVocalSeparator.separate() handles subprocess failure gracefully."""
    import inspect
    import subprocess
    from unittest.mock import patch

    from app.util.process_manager import SubprocessManager

    in_wav = tmp_path / "in.wav"
    in_wav.write_bytes(b"RIFF dummy")
    out_dir = tmp_path / "out"

    sep = DemucsVocalSeparator(model_name="htdemucs")
    valid_popen_args = set(inspect.signature(subprocess.Popen.__init__).parameters.keys())

    def fake_run_tracked(cmd, **kwargs):
        for kw in kwargs:
            if kw not in valid_popen_args:
                raise TypeError(f"Popen.__init__() got an unexpected keyword argument '{kw}'")
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="demucs failed with out of memory")

    with (
        patch.object(sep, "is_available", return_value=True),
        patch.object(SubprocessManager, "run_tracked", side_effect=fake_run_tracked) as mock_run,
    ):
        res = sep.separate(in_wav, out_dir)

    assert mock_run.call_count == 1
    call_args, call_kwargs = mock_run.call_args
    assert "check" not in call_kwargs
    for kw in call_kwargs:
        assert kw in valid_popen_args, f"Invalid keyword argument passed: {kw}"

    assert res.success is False
    assert res.method == "error"
    assert res.background_path is None
    assert res.vocals_path is None
