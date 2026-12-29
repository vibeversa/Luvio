"""Runtime path and bundled-binary resolution helpers for source and frozen builds."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

APP_NAME = "Luvio"


def is_frozen() -> bool:
    """Return True when running inside a frozen bundle (e.g. PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Return the read-only root containing packaged application resources.

    In a PyInstaller bundle this is ``sys._MEIPASS`` (or the executable parent
    if ``_MEIPASS`` is absent). In a source checkout this is the repository root.
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_user_data_dir(
    app_name: str = APP_NAME,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the platform-appropriate writable user data directory."""
    active_platform = sys.platform if platform is None else platform
    active_env = os.environ if env is None else env
    active_home = Path.home() if home is None else home

    if active_platform == "win32":
        local_app_data = active_env.get("LOCALAPPDATA") or active_env.get("APPDATA")
        if local_app_data:
            return Path(local_app_data) / app_name
        return active_home / "AppData" / "Local" / app_name

    if active_platform == "darwin":
        return active_home / "Library" / "Application Support" / app_name

    xdg_data = active_env.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / app_name.lower()
    return active_home / ".local" / "share" / app_name.lower()


def get_user_config_dir(
    app_name: str = APP_NAME,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the platform-appropriate writable user configuration directory."""
    active_platform = sys.platform if platform is None else platform
    active_env = os.environ if env is None else env
    active_home = Path.home() if home is None else home

    if active_platform == "win32":
        app_data = active_env.get("APPDATA") or active_env.get("LOCALAPPDATA")
        if app_data:
            return Path(app_data) / app_name
        return active_home / "AppData" / "Roaming" / app_name

    if active_platform == "darwin":
        return active_home / "Library" / "Application Support" / app_name

    xdg_config = active_env.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config) / app_name.lower()
    return active_home / ".config" / app_name.lower()


def get_default_job_dir() -> Path:
    """Return the default base job directory for Studio and Desktop."""
    if is_frozen():
        return get_user_data_dir()
    return Path(".dub")


def get_default_env_path() -> Path:
    """Return the default ``.env`` file path for reading/writing settings."""
    if is_frozen():
        return get_user_config_dir() / ".env"
    return Path(__file__).resolve().parent.parent.parent / ".env"


def _candidate_binary_dirs() -> list[Path]:
    """Return ordered directories to check for bundled executables."""
    if not is_frozen():
        return []
    exe_dir = Path(sys.executable).resolve().parent
    bundle_dir = get_bundle_dir()
    candidates = [
        exe_dir / "bin",
        exe_dir,
        bundle_dir / "bin",
        bundle_dir,
    ]
    # macOS .app bundle: <App>.app/Contents/MacOS/<exe> -> Contents/Resources/bin
    resources_bin = exe_dir.parent / "Resources" / "bin"
    if resources_bin not in candidates:
        candidates.append(resources_bin)
    # Deduplicate while preserving order
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def _is_executable_file(path: Path, *, platform: str | None = None) -> bool:
    """Return True if path exists as a file and is executable on this platform."""
    if not path.is_file():
        return False
    active_platform = sys.platform if platform is None else platform
    if active_platform == "win32":
        return True
    return os.access(path, os.X_OK)


def find_bundled_binary(
    name: str,
    *,
    platform: str | None = None,
    search_dirs: list[Path] | None = None,
) -> Path | None:
    """Locate an executable in bundled app resources first, then ``PATH``.

    When running from source and ``search_dirs`` is not provided, this delegates
    directly to :func:`shutil.which`.
    """
    active_platform = sys.platform if platform is None else platform
    dirs = _candidate_binary_dirs() if search_dirs is None else search_dirs
    filenames = [f"{name}.exe", name] if active_platform == "win32" else [name]

    for directory in dirs:
        for filename in filenames:
            candidate = directory / filename
            if _is_executable_file(candidate, platform=active_platform):
                return candidate

    found = shutil.which(name)
    return Path(found) if found is not None else None
