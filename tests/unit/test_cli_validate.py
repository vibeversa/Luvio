"""Unit tests for CLI --validate flag and argument handling."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.cli import main
from app.orchestration import manifest as v2manifest
from app.progress import ExitCode


def test_cli_validate_success(capsys) -> None:
    """(a) Valid job dir -> exit code 0, stdout contains 'OK' summary."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "sample.mp4"
        input_file.write_bytes(b"content")

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="test-valid-cli",
            input_path=input_file,
        )

        test_args = ["dub.py", "--validate", "test-valid-cli", "--job-dir", str(base_dir)]
        with patch.object(sys, "argv", test_args):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == ExitCode.SUCCESS

        captured = capsys.readouterr()
        assert "Job test-valid-cli: OK" in captured.out
        assert "[OK]   manifest_exists" in captured.out


def test_cli_validate_missing_input_file(capsys) -> None:
    """(b) Job dir with missing input file -> exit code 20, stdout contains 'FAIL' for input_file_exists."""
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        input_file = base_dir / "nonexistent.mp4"

        job_dir, _manifest = v2manifest.create_job(
            base=base_dir,
            job_id="test-missing-file-cli",
            input_path=input_file,
        )

        test_args = ["dub.py", "--validate", "test-missing-file-cli", "--job-dir", str(base_dir)]
        with patch.object(sys, "argv", test_args):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == ExitCode.INPUT_ERROR

        captured = capsys.readouterr()
        assert "[FAIL] input_file_exists" in captured.out
        assert "checks passed" in captured.out


def test_cli_validate_mutually_exclusive_with_input(capsys) -> None:
    """(c) --validate with --input (both set) -> argparse error, exit code 2."""
    test_args = ["dub.py", "--validate", "some-job", "--input", "input.mp4"]
    with patch.object(sys, "argv", test_args):
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == ExitCode.CLI_USAGE_ERROR

    captured = capsys.readouterr()
    assert "mutually exclusive" in captured.err


def test_cli_validate_unexpected_exception(capsys) -> None:
    """Unexpected exception in validate_job exits with INTERNAL_ERROR (60)."""
    with patch("app.studio.application.StudioApplication.validate_job", side_effect=RuntimeError("disk exploded")):
        test_args = ["dub.py", "--validate", "boom-job"]
        with patch.object(sys, "argv", test_args):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == ExitCode.INTERNAL_ERROR

        captured = capsys.readouterr()
        assert "Error validating job boom-job: disk exploded" in captured.err
