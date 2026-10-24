"""Offline verification of yt-dlp flags used by build_ytdlp_command."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from app.media.download import build_ytdlp_command

YTDLP_BIN = shutil.which("yt-dlp")


@pytest.mark.integration
@pytest.mark.skipif(YTDLP_BIN is None, reason="yt-dlp executable not found on PATH")
def test_ytdlp_flags_appear_in_help_output(tmp_path) -> None:
    """Run yt-dlp --help strictly offline and verify that all flags used by build_ytdlp_command are supported."""
    assert YTDLP_BIN is not None
    proc = subprocess.run(
        [YTDLP_BIN, "--help"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    help_text = proc.stdout

    # Build sample command to inspect flags
    sample_cmd = build_ytdlp_command(YTDLP_BIN, "https://example.com/video", tmp_path)

    long_flags = [arg for arg in sample_cmd if arg.startswith("--") and arg != "--"]
    for flag in long_flags:
        assert flag in help_text, f"Long flag {flag} not found in yt-dlp --help"

    # Also assert short flags -f and -o appear
    assert "-f," in help_text or "-f " in help_text or "--format" in help_text
    assert "-o," in help_text or "-o " in help_text or "--output" in help_text
