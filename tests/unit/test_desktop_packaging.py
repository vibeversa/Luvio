"""Unit tests for frozen-application paths, bundled binaries, and smoke test."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app import config as app_config
from app import ffmpeg as app_ffmpeg
from app.desktop import run_smoke_test
from app.errors import FFmpegNotFoundError
from app.media import extract as media_extract
from app.media import probe as media_probe
from app.studio import dialog as studio_dialog
from app.studio import server as studio_server
from app.util import paths as runtime_paths


class TestRuntimePaths:
    def test_is_frozen_reflects_sys_frozen(self) -> None:
        with patch.object(sys, "frozen", False, create=True):
            assert runtime_paths.is_frozen() is False
        with patch.object(sys, "frozen", True, create=True):
            assert runtime_paths.is_frozen() is True

    def test_get_bundle_dir_source_vs_frozen(self, tmp_path: Path) -> None:
        with patch.object(sys, "frozen", False, create=True):
            assert runtime_paths.get_bundle_dir() == Path(runtime_paths.__file__).resolve().parent.parent.parent

        meipass = tmp_path / "meipass"
        meipass.mkdir()
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(meipass), create=True):
            assert runtime_paths.get_bundle_dir() == meipass

        fake_exe = tmp_path / "dist" / "Luvio"
        fake_exe.parent.mkdir(parents=True)
        fake_exe.write_text("", encoding="utf-8")
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "_MEIPASS", None, create=True),
            patch.object(sys, "executable", str(fake_exe)),
        ):
            assert runtime_paths.get_bundle_dir() == fake_exe.parent.resolve()

    def test_user_data_and_config_dirs_per_platform(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        assert runtime_paths.get_user_data_dir(
            platform="win32",
            env={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
            home=home,
        ) == Path(r"C:\Users\u\AppData\Local") / "Luvio"
        assert runtime_paths.get_user_config_dir(
            platform="win32",
            env={"APPDATA": r"C:\Users\u\AppData\Roaming"},
            home=home,
        ) == Path(r"C:\Users\u\AppData\Roaming") / "Luvio"
        assert runtime_paths.get_user_data_dir(platform="win32", env={}, home=home) == (
            home / "AppData" / "Local" / "Luvio"
        )
        assert runtime_paths.get_user_config_dir(platform="win32", env={}, home=home) == (
            home / "AppData" / "Roaming" / "Luvio"
        )

        assert runtime_paths.get_user_data_dir(platform="darwin", env={}, home=home) == (
            home / "Library" / "Application Support" / "Luvio"
        )
        assert runtime_paths.get_user_config_dir(platform="darwin", env={}, home=home) == (
            home / "Library" / "Application Support" / "Luvio"
        )

        xdg_data = tmp_path / "xdg-data"
        xdg_cfg = tmp_path / "xdg-cfg"
        assert runtime_paths.get_user_data_dir(
            platform="linux", env={"XDG_DATA_HOME": str(xdg_data)}, home=home
        ) == xdg_data / "luvio"
        assert runtime_paths.get_user_config_dir(
            platform="linux", env={"XDG_CONFIG_HOME": str(xdg_cfg)}, home=home
        ) == xdg_cfg / "luvio"
        assert runtime_paths.get_user_data_dir(platform="linux", env={}, home=home) == (
            home / ".local" / "share" / "luvio"
        )
        assert runtime_paths.get_user_config_dir(platform="linux", env={}, home=home) == (
            home / ".config" / "luvio"
        )

    def test_defaults_preserve_source_and_redirect_frozen(self, tmp_path: Path) -> None:
        with patch.object(sys, "frozen", False, create=True):
            assert runtime_paths.get_default_job_dir() == Path(".dub")
            assert runtime_paths.get_default_env_path() == (
                Path(runtime_paths.__file__).resolve().parent.parent.parent / ".env"
            )

        data_dir = tmp_path / "data"
        cfg_dir = tmp_path / "cfg"
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(runtime_paths, "get_user_data_dir", return_value=data_dir),
            patch.object(runtime_paths, "get_user_config_dir", return_value=cfg_dir),
        ):
            assert runtime_paths.get_default_job_dir() == data_dir
            assert runtime_paths.get_default_env_path() == cfg_dir / ".env"


class TestBundledBinaryDiscovery:
    def test_prefers_bundled_executable_and_checks_permissions_on_posix(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        non_exec = bin_dir / "ffmpeg"
        non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
        non_exec.chmod(stat.S_IRUSR | stat.S_IWUSR)

        with patch("shutil.which", return_value="/usr/bin/ffmpeg"):
            found = runtime_paths.find_bundled_binary("ffmpeg", platform="linux", search_dirs=[bin_dir])
            assert found == Path("/usr/bin/ffmpeg")

        non_exec.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        with patch("shutil.which", return_value="/usr/bin/ffmpeg"):
            found = runtime_paths.find_bundled_binary("ffmpeg", platform="linux", search_dirs=[bin_dir])
            assert found == non_exec

    def test_checks_exe_suffix_on_windows(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        ffmpeg_exe = bin_dir / "ffmpeg.exe"
        ffmpeg_exe.write_bytes(b"MZ")

        with patch("shutil.which", return_value=None):
            found = runtime_paths.find_bundled_binary("ffmpeg", platform="win32", search_dirs=[bin_dir])
            assert found == ffmpeg_exe

    @pytest.mark.parametrize(
        "finder",
        [
            app_ffmpeg.find_ffmpeg,
            app_ffmpeg.find_ffprobe,
            media_extract.find_ffmpeg,
            media_probe.find_ffprobe,
        ],
    )
    def test_missing_binary_raises_actionable_error(self, finder: object) -> None:
        with patch.object(sys, "frozen", False, create=True), patch("shutil.which", return_value=None):
            with pytest.raises(FFmpegNotFoundError, match="bundled application resources or PATH"):
                finder()  # type: ignore[operator]


class TestFrozenStaticAndConfig:
    def test_resolve_static_dir_in_frozen_mode(self, tmp_path: Path) -> None:
        meipass = tmp_path / "bundle"
        static_dir = meipass / "app" / "studio" / "static"
        static_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")

        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(meipass), create=True):
            assert studio_server._resolve_static_dir() == static_dir

    def test_update_env_file_uses_frozen_config_path(self, tmp_path: Path) -> None:
        frozen_env = tmp_path / "user-config" / ".env"
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(runtime_paths, "get_default_env_path", return_value=frozen_env),
        ):
            written = app_config.update_env_file({"DUB_LOG_LEVEL": "DEBUG"}, path=".env")
            assert written == frozen_env
            assert frozen_env.exists()
            assert "DUB_LOG_LEVEL=DEBUG" in frozen_env.read_text(encoding="utf-8")


class TestFrozenFilePicker:
    def test_frozen_mode_never_spawns_sys_executable(self) -> None:
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.dict(sys.modules, {"webview": None}),
            patch("subprocess.run") as mock_run,
        ):
            path, error = studio_dialog.pick_file_dialog_detailed()
            mock_run.assert_not_called()
            assert path is None
            assert error is not None
            assert "packaged desktop build" in error

    def test_frozen_mode_delegates_to_active_webview_window(self) -> None:
        fake_window = MagicMock()
        fake_window.create_file_dialog.return_value = ["/tmp/sample.mp4"]
        fake_webview = MagicMock()
        fake_webview.windows = [fake_window]
        fake_webview.FileDialog.OPEN = "OPEN"

        with (
            patch.object(sys, "frozen", True, create=True),
            patch.dict(sys.modules, {"webview": fake_webview}),
            patch("subprocess.run") as mock_run,
        ):
            path, error = studio_dialog.pick_file_dialog_detailed()
            mock_run.assert_not_called()
            assert path == "/tmp/sample.mp4"
            assert error is None

        fake_window.create_file_dialog.return_value = None
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.dict(sys.modules, {"webview": fake_webview}),
        ):
            path, error = studio_dialog.pick_file_dialog_detailed()
            assert path is None
            assert error is None


class TestSmokeTest:
    def test_run_smoke_test_succeeds_and_writes_report(self, tmp_path: Path) -> None:
        report_file = tmp_path / "smoke.json"
        exit_code = run_smoke_test(report_path=report_file)
        assert exit_code == 0
        data = json.loads(report_file.read_text(encoding="utf-8"))
        assert data["ok"] is True
        assert data["checks"]["static_file:index.html"] is True
        assert data["checks"]["http:/static/index.html"]["status"] == 200
        assert data["checks"]["http:/api/jobs"]["status"] == 200
        assert data["checks"]["shutdown_completed"] is True
        # Ensure placeholder key was cleaned up if absent
        if os.environ.get("GOOGLE_API_KEY") == "smoke-test-placeholder-key":
            pytest.fail("Smoke test leaked placeholder GOOGLE_API_KEY into os.environ")
