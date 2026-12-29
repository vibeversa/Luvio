"""Focused offline unit tests for the Linux GTK native download fallback."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.desktop import install_linux_gtk_download_fallback, resolve_linux_download_dir


class TestResolveLinuxDownloadDir:
    def test_preserves_valid_glib_directory(self, tmp_path: Path) -> None:
        glib_dir = tmp_path / "glib-downloads"
        glib_dir.mkdir()
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        (home_dir / "Downloads").mkdir()
        temp_dir = tmp_path / "tmp"
        temp_dir.mkdir()

        resolved = resolve_linux_download_dir(
            str(glib_dir),
            home_dir=home_dir,
            temp_dir=temp_dir,
        )
        assert resolved == str(glib_dir)

    def test_none_glib_dir_prefers_existing_downloads(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "home"
        downloads_dir = home_dir / "Downloads"
        downloads_dir.mkdir(parents=True)
        temp_dir = tmp_path / "tmp"
        temp_dir.mkdir()

        resolved = resolve_linux_download_dir(None, home_dir=home_dir, temp_dir=temp_dir)
        assert resolved == str(downloads_dir)

    def test_none_glib_dir_falls_back_to_home_then_temp(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        temp_dir = tmp_path / "tmp"
        temp_dir.mkdir()

        assert resolve_linux_download_dir(None, home_dir=home_dir, temp_dir=temp_dir) == str(home_dir)

        missing_home = tmp_path / "missing-home"
        assert resolve_linux_download_dir(None, home_dir=missing_home, temp_dir=temp_dir) == str(temp_dir)

    def test_nonexistent_or_file_glib_dir_triggers_fallback(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "home"
        downloads_dir = home_dir / "Downloads"
        downloads_dir.mkdir(parents=True)
        temp_dir = tmp_path / "tmp"
        temp_dir.mkdir()

        missing_dir = tmp_path / "does-not-exist"
        assert resolve_linux_download_dir(str(missing_dir), home_dir=home_dir, temp_dir=temp_dir) == str(
            downloads_dir
        )

        not_a_dir = tmp_path / "regular-file"
        not_a_dir.write_text("x", encoding="utf-8")
        assert resolve_linux_download_dir(str(not_a_dir), home_dir=home_dir, temp_dir=temp_dir) == str(downloads_dir)

    def test_unwritable_directory_triggers_fallback(self, tmp_path: Path) -> None:
        glib_dir = tmp_path / "readonly-glib"
        glib_dir.mkdir()
        home_dir = tmp_path / "home"
        downloads_dir = home_dir / "Downloads"
        downloads_dir.mkdir(parents=True)
        temp_dir = tmp_path / "tmp"
        temp_dir.mkdir()

        real_access = os.access

        def _fake_access(path: object, mode: int) -> bool:
            if Path(str(path)) == glib_dir:
                return False
            return real_access(path, mode)  # type: ignore[arg-type]

        with patch("app.desktop.os.access", side_effect=_fake_access):
            resolved = resolve_linux_download_dir(
                str(glib_dir),
                home_dir=home_dir,
                temp_dir=temp_dir,
            )
        assert resolved == str(downloads_dir)

    def test_returns_none_when_no_candidate_is_usable(self, tmp_path: Path) -> None:
        missing_home = tmp_path / "missing-home"
        missing_temp = tmp_path / "missing-tmp"
        assert resolve_linux_download_dir(None, home_dir=missing_home, temp_dir=missing_temp) is None


class TestInstallLinuxGtkDownloadFallback:
    @staticmethod
    def _make_fake_gtk_module(glib_dir: str | None) -> types.ModuleType:
        mod = types.ModuleType("webview.platforms.gtk")

        class _FakeFileDialog:
            SAVE = 1

        class _FakeUserDirectory:
            DIRECTORY_DOWNLOAD = 2

        glib_mod = types.SimpleNamespace(
            UserDirectory=_FakeUserDirectory,
            get_user_special_dir=MagicMock(return_value=glib_dir),
            filename_to_uri=MagicMock(side_effect=lambda p: f"file://{p}"),
        )

        class _FakeBrowserView:
            def on_download_decide_destination(self, download: object, suggested_filename: str) -> None:
                raise AssertionError("original method should have been replaced")

        mod.FileDialog = _FakeFileDialog  # type: ignore[attr-defined]
        mod.glib = glib_mod  # type: ignore[attr-defined]
        mod.BrowserView = _FakeBrowserView  # type: ignore[attr-defined]
        return mod

    @pytest.mark.parametrize("platform", ["win32", "darwin"])
    def test_noop_on_non_linux_platforms(self, platform: str) -> None:
        fake_gtk = self._make_fake_gtk_module(None)
        original = fake_gtk.BrowserView.on_download_decide_destination
        with patch.dict(sys.modules, {"webview.platforms.gtk": fake_gtk}):
            assert install_linux_gtk_download_fallback(platform=platform) is False
        assert fake_gtk.BrowserView.on_download_decide_destination is original

    def test_cancels_download_safely_when_no_destination_usable(self) -> None:
        fake_gtk = self._make_fake_gtk_module(None)
        with patch.dict(sys.modules, {"webview.platforms.gtk": fake_gtk}):
            assert install_linux_gtk_download_fallback(platform="linux") is True
            # Idempotent second install
            assert install_linux_gtk_download_fallback(platform="linux") is True

            view = fake_gtk.BrowserView()
            view.create_file_dialog = MagicMock()
            download = MagicMock()

            with patch("app.desktop.resolve_linux_download_dir", return_value=None):
                view.on_download_decide_destination(download, "final.mp4")

            view.create_file_dialog.assert_not_called()
            download.cancel.assert_called_once()
            download.set_destination.assert_not_called()

    def test_passes_resolved_fallback_dir_to_save_dialog(self, tmp_path: Path) -> None:
        fake_gtk = self._make_fake_gtk_module(None)
        dest_file = str(tmp_path / "final.mp4")
        with patch.dict(sys.modules, {"webview.platforms.gtk": fake_gtk}):
            assert install_linux_gtk_download_fallback(platform="linux") is True

            view = fake_gtk.BrowserView()
            view.create_file_dialog = MagicMock(return_value=(dest_file,))
            download = MagicMock()

            with patch("app.desktop.resolve_linux_download_dir", return_value=str(tmp_path)):
                view.on_download_decide_destination(download, "final.mp4")

            view.create_file_dialog.assert_called_once_with(
                fake_gtk.FileDialog.SAVE,
                str(tmp_path),
                False,
                "final.mp4",
                (),
            )
            download.set_destination.assert_called_once_with(f"file://{dest_file}")
            download.cancel.assert_not_called()
