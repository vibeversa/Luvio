"""Unit tests for subprocess command line redaction and sensitive data protection."""

from __future__ import annotations

import subprocess
import sys

import pytest

from app.util.process_manager import SENSITIVE_CLI_FLAGS, SubprocessManager, redact_cmd

ALLOWLISTED_FLAGS = [
    "--api-key",
    "--token",
    "--password",
    "--username",
    "--video-password",
    "--ap-password",
    "--ap-username",
    "--cookies",
    "--cookies-from-browser",
    "--header",
    "--add-header",
    "--proxy",
]


def test_sensitive_flags_allowlist_matches_spec():
    """Verify all 12 allowlisted flags are present in SENSITIVE_CLI_FLAGS."""
    assert SENSITIVE_CLI_FLAGS == frozenset(ALLOWLISTED_FLAGS)


@pytest.mark.parametrize("flag", ALLOWLISTED_FLAGS)
def test_redact_cmd_separate_flag_form(flag: str):
    """Verify '--flag value' form is properly redacted and input is not mutated."""
    orig_cmd = ["tool", flag, "secret_value_123", "--other", "val"]
    input_copy = list(orig_cmd)
    redacted = redact_cmd(orig_cmd)

    assert redacted == ["tool", flag, "***", "--other", "val"]
    # Input must not be mutated
    assert orig_cmd == input_copy


@pytest.mark.parametrize("flag", ALLOWLISTED_FLAGS)
def test_redact_cmd_equals_flag_form(flag: str):
    """Verify '--flag=value' form is properly redacted and input is not mutated."""
    orig_cmd = ["tool", f"{flag}=secret_value_123", "--other", "val"]
    input_copy = list(orig_cmd)
    redacted = redact_cmd(orig_cmd)

    assert redacted == ["tool", f"{flag}=***", "--other", "val"]
    # Input must not be mutated
    assert orig_cmd == input_copy


def test_redact_cmd_trailing_flag_without_value():
    """A sensitive flag at the end of the argument list does not raise IndexError."""
    cmd = ["tool", "--api-key"]
    redacted = redact_cmd(cmd)
    assert redacted == ["tool", "--api-key"]


def test_existing_ffmpeg_ffprobe_demucs_flags_unchanged():
    """Real FFmpeg/FFprobe/Demucs command shapes in this repo come out unchanged."""
    # Representative flags from app/ffmpeg.py, app/media/timing.py, app/media/separation.py
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        "input.mp4",
        "-filter:a",
        "atempo=1.25",
        "-f",
        "mp4",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-c:v",
        "copy",
        "-map",
        "0:v:0",
        "-pix_fmt",
        "yuv420p",
        "-shortest",
        "output.mp4",
    ]
    assert redact_cmd(cmd) == cmd

    ffprobe_cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "input.wav",
    ]
    assert redact_cmd(ffprobe_cmd) == ffprobe_cmd

    demucs_cmd = [
        sys.executable,
        "-m",
        "demucs.separate",
        "--two-stems=vocals",
        "-n",
        "htdemucs",
        "-o",
        "output_dir",
        "input.wav",
    ]
    assert redact_cmd(demucs_cmd) == demucs_cmd


def test_substring_heuristics_not_masked():
    """Flags that merely contain 'key', 'auth', or 'token' in their name are NOT masked."""
    cmd = [
        "ffmpeg",
        "--keyframe-interval=10",
        "--keyframe-interval",
        "10",
        "--token-count=50",
        "-metadata",
        "author=SecretAuthor",
        "-metadata",
        "key=value",
    ]
    assert redact_cmd(cmd) == cmd


def test_short_flags_like_p_and_k_not_masked():
    """Short flags like '-p 8765' or '-k val' are NOT masked (no short flag heuristics)."""
    cmd = ["uvicorn", "app.main:app", "-p", "8765", "-k", "uvloop", "--host", "127.0.0.1"]
    assert redact_cmd(cmd) == cmd


def test_completed_process_args_are_redacted():
    """CompletedProcess.args carries the redacted command list."""
    cmd = [sys.executable, "-c", "print('hello')", "--api-key=SECRET_VAL", "--token", "SECRET_TOKEN"]
    res = SubprocessManager.run_tracked(cmd)

    assert isinstance(res.args, list)
    assert "--api-key=***" in res.args
    assert "--token" in res.args
    assert res.args[res.args.index("--token") + 1] == "***"
    assert "SECRET_VAL" not in " ".join(res.args)
    assert "SECRET_TOKEN" not in " ".join(res.args)
    assert res.stdout.strip() == "hello"


def test_called_process_error_cmd_is_redacted():
    """CalledProcessError.cmd carries the redacted command list."""
    cmd = [sys.executable, "-c", "import sys; sys.exit(42)", "--password", "SECRET_PW"]
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        SubprocessManager.run_tracked(cmd, check=True)

    err = exc_info.value
    assert err.returncode == 42
    assert isinstance(err.cmd, list)
    assert "--password" in err.cmd
    assert err.cmd[err.cmd.index("--password") + 1] == "***"
    assert "SECRET_PW" not in " ".join(err.cmd)
    assert "SECRET_PW" not in str(err)


def test_timeout_expired_cmd_is_redacted():
    """TimeoutExpired.cmd carries the redacted command list."""
    cmd = [
        sys.executable,
        "-c",
        "import time; time.sleep(10)",
        "--proxy=http://user:secret@proxy.com:8080",
    ]
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        SubprocessManager.run_tracked(cmd, timeout=0.1)

    err = exc_info.value
    assert isinstance(err.cmd, list)
    assert "--proxy=***" in err.cmd
    assert "secret@proxy.com" not in " ".join(err.cmd)
    assert "secret@proxy.com" not in str(err)
