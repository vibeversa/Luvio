"""Characterization tests for native file picker dialog helper (app/studio/dialog.py)."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

from app.studio.dialog import (
    pick_file_dialog,
    pick_file_dialog_detailed,
)


class TestPickFileDialog:
    """Tests for pick_file_dialog and pick_file_dialog_detailed with mocked subprocess."""

    def test_success_returns_path(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-c", "..."],
            returncode=0,
            stdout=json.dumps({"path": "C:\\videos\\sample.mp4"}),
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            path, err = pick_file_dialog_detailed(timeout=30)
            mock_run.assert_called_once()
            assert mock_run.call_args.kwargs.get("timeout") == 30
            assert path == "C:\\videos\\sample.mp4"
            assert err is None

            # Test convenience wrapper pick_file_dialog()
            assert pick_file_dialog() == "C:\\videos\\sample.mp4"

    def test_user_cancelled_returns_none_and_no_error(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-c", "..."],
            returncode=0,
            stdout=json.dumps({"path": None}),
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            path, err = pick_file_dialog_detailed()
            mock_run.assert_called_once()
            assert path is None
            assert err is None
            assert pick_file_dialog() is None

    def test_timeout_handled_gracefully(self) -> None:
        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["python"], timeout=10),
        ) as mock_run:
            path, err = pick_file_dialog_detailed(timeout=10)
            mock_run.assert_called_once()
            assert path is None
            assert err is not None
            assert "File dialog timed out after 10s" in err
            assert pick_file_dialog() is None

    def test_nonzero_exit_with_stderr_handled_gracefully(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-c", "..."],
            returncode=1,
            stdout="",
            stderr="X11 connection rejected",
        )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            path, err = pick_file_dialog_detailed()
            mock_run.assert_called_once()
            assert path is None
            assert err is not None
            assert "X11 connection rejected" in err
            assert pick_file_dialog() is None

    def test_tkinter_error_in_json_output(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-c", "..."],
            returncode=0,
            stdout=json.dumps({"path": None, "error": "no display name and no $DISPLAY environment variable"}),
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            path, err = pick_file_dialog_detailed()
            mock_run.assert_called_once()
            assert path is None
            assert err == "no display name and no $DISPLAY environment variable"

    def test_unparseable_output_handled_gracefully(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python", "-c", "..."],
            returncode=0,
            stdout="CRITICAL ERROR: corrupt memory",
            stderr="",
        )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            path, err = pick_file_dialog_detailed()
            mock_run.assert_called_once()
            assert path is None
            assert err is not None
            assert "File picker returned unreadable output" in err

    def test_subprocess_launch_exception_handled_gracefully(self) -> None:
        with patch("subprocess.run", side_effect=OSError("executable not found")) as mock_run:
            path, err = pick_file_dialog_detailed()
            mock_run.assert_called_once()
            assert path is None
            assert err is not None
            assert "Could not launch file picker: executable not found" in err
