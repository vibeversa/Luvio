# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Luvio Desktop (one-directory build).

Builds an unsigned experimental testing distribution on native runners:
  - Windows: dist/Luvio/Luvio.exe
  - macOS:   dist/Luvio.app
  - Linux:   dist/Luvio/Luvio

FFmpeg and FFprobe binaries are placed into dist/Luvio/bin (or
dist/Luvio.app/Contents/Resources/bin on macOS) by the packaging workflow
after PyInstaller finishes so they are not mangled by binary analysis.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # type: ignore[name-defined]  # noqa: F821
STATIC_DIR = ROOT / "app" / "studio" / "static"

datas = [
    (str(STATIC_DIR), "app/studio/static"),
]
datas += collect_data_files("webview")

hiddenimports = [
    "app",
    "app.desktop",
    "app.studio",
    "app.studio.server",
    "app.studio.application",
    "app.studio.dialog",
    "app.config",
    "app.ffmpeg",
    "app.util.paths",
    "app.util.process_manager",
    "webview",
]
hiddenimports += collect_submodules("app.orchestration")
hiddenimports += collect_submodules("app.media")
hiddenimports += collect_submodules("app.transcription")
hiddenimports += collect_submodules("app.translation")
hiddenimports += collect_submodules("app.tts")
hiddenimports += collect_submodules("app.alignment")

if sys.platform == "win32":
    hiddenimports += ["webview.platforms.winforms", "webview.platforms.edgechromium", "clr_loader", "pythonnet"]
elif sys.platform == "darwin":
    hiddenimports += ["webview.platforms.cocoa", "AppKit", "Foundation", "WebKit", "PyObjCTools.AppHelper"]
elif sys.platform.startswith("linux"):
    hiddenimports += ["webview.platforms.gtk", "gi", "gi.repository.Gtk", "gi.repository.WebKit2", "gi.repository.GLib"]

excludes = [
    "pytest",
    "mypy",
    "ruff",
    "pip",
]

a = Analysis(  # noqa: F821
    [str(ROOT / "app" / "desktop.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Luvio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Luvio",
)

if sys.platform == "darwin":
    app = BUNDLE(  # noqa: F821
        coll,
        name="Luvio.app",
        bundle_identifier="com.luvio.desktop",
        info_plist={
            "CFBundleName": "Luvio",
            "CFBundleDisplayName": "Luvio",
            "CFBundleShortVersionString": "0.1.0",
            "CFBundleVersion": "0.1.0",
            "NSHighResolutionCapable": True,
        },
    )
