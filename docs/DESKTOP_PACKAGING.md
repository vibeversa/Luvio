# Luvio Desktop Packaging (Experimental Testing Builds)

> **Status:** Experimental unsigned testing distributions only.  
> These builds are **not** production releases and have **not** yet completed native GUI runtime validation on Windows or macOS.

## Overview

Luvio Desktop is packaged using **PyInstaller (one-directory mode)** on native GitHub Actions runners via [`.github/workflows/desktop-package.yml`](../.github/workflows/desktop-package.yml) and [`packaging/luvio.spec`](../packaging/luvio.spec).

One-directory packaging is used intentionally for reliability and easier debugging of native WebView and Python dependencies.

| Platform | Runner | Architecture | Artifact |
| --- | --- | --- | --- |
| Windows | `windows-latest` | `x64` | `luvio-desktop-windows-x64` (`Luvio-windows-x64.zip`) |
| macOS | `macos-latest` | Native runner arch (typically `arm64`, **not** universal) | `luvio-desktop-macos-<arch>` (`Luvio-macos-<arch>.zip`) |
| Linux | `ubuntu-latest` | `x64` | `luvio-desktop-linux-x64` (`Luvio-linux-x64.tar.gz`) |

Each artifact directory also includes:
- `<archive>.sha256` — SHA-256 checksum
- `build-metadata-<platform>-<arch>.json` — commit SHA, Python version, PyInstaller version, FFmpeg source/version, and signing/runtime-test flags

## Triggering a Build & Downloading Artifacts

The workflow runs automatically on pushes to `main`, and can be triggered manually from GitHub:

1. Open **Actions → Desktop Package**.
2. Click **Run workflow** on `main` (or open a completed run).
3. Under **Artifacts**, download the archive for your OS.

Artifacts are retained for **30 days**. No GitHub Releases are created automatically.

## Dependencies: Bundled vs. OS Prerequisites vs. Optional

| Category | Windows | macOS | Linux |
| --- | --- | --- | --- |
| **Bundled in archive** | Python runtime, Luvio backend, Web Studio static files, pywebview + pythonnet, `ffmpeg.exe` & `ffprobe.exe` (gyan.dev 7.1 essentials) | Python runtime, Luvio backend, Web Studio static files, pywebview + PyObjC, `ffmpeg` & `ffprobe` (copied from Homebrew; see limitations) | Python runtime, Luvio backend, Web Studio static files, pywebview, `ffmpeg` & `ffprobe` (copied from Ubuntu apt; see limitations) |
| **OS prerequisite** | Microsoft Edge WebView2 Runtime (preinstalled on most Windows 10/11 systems) and .NET Framework 4.6.2+ | macOS with WKWebView (built into macOS) | GTK 3 (`libgtk-3-0`), WebKitGTK 4.1 (`libwebkit2gtk-4.1-0`), GObject introspection (`gir1.2-gtk-3.0`, `gir1.2-webkit2-4.1`) |
| **Optional codecs** | System media codecs | System media codecs | `gstreamer1.0-plugins-bad` and `gstreamer1.0-libav` for H.264/AAC MP4 playback inside WebKitGTK |

## Verifying Checksums

- **Windows (PowerShell):**
  ```powershell
  Get-FileHash .\Luvio-windows-x64.zip -Algorithm SHA256
  Get-Content .\Luvio-windows-x64.zip.sha256
  ```
- **macOS:**
  ```bash
  shasum -a 256 -c Luvio-macos-*.zip.sha256
  ```
- **Linux:**
  ```bash
  sha256sum -c Luvio-linux-x64.tar.gz.sha256
  ```

## Installation & First Launch

### Windows (unsigned)
1. Extract `Luvio-windows-x64.zip` to a folder you control (e.g. `C:\Apps\Luvio`).
2. Run `Luvio.exe`.
3. Windows Defender SmartScreen may warn that the app is unrecognized because it is unsigned. Click **More info → Run anyway** only if you trust the build and verified its checksum.

### macOS (unsigned, not notarized)
1. Extract `Luvio-macos-<arch>.zip` and move `Luvio.app` to `/Applications` (or run in place).
2. Gatekeeper may block the first launch because the app is unsigned and not notarized. Right-click `Luvio.app` → **Open**, or remove quarantine only if you verified the checksum:
   ```bash
   xattr -dr com.apple.quarantine Luvio.app
   ```

### Linux
1. Ensure GTK 3 and WebKitGTK 4.1 runtime packages are installed (plus optional GStreamer plugins for MP4 playback).
2. Extract:
   ```bash
   tar -xzf Luvio-linux-x64.tar.gz
   ./Luvio/Luvio
   ```

### First-Launch Setup: Google API Key
Luvio Desktop launches normally **without** a pre-configured Google API key — you do **not** need to create a `.env` file manually before opening the app.

On first launch:
1. Open Luvio Desktop. A banner notifies you that no Google API key is configured yet.
2. Click **Open Settings** (or navigate to **Settings → Google API Configuration**).
3. Enter your Google API key in the masked password field (use **Show/Hide** if needed) and click **Save Key**.
4. The key is saved locally (never embedded in the application package) and **takes effect immediately** for subsequent jobs — no restart is required.
   - Note: Saving validates input format locally; it does not call the Google API until you start a job.
5. To replace an existing key later, enter a new key in **Settings → Google API Configuration** and click **Save Key**. Existing saved keys are never displayed back in the UI.

### Writable Data & Configuration Locations
Packaged builds never write user jobs or `.env` files into the read-only installation folder:
- **Windows:** Jobs in `%LOCALAPPDATA%\Luvio`, config (`.env`) in `%APPDATA%\Luvio\.env`
- **macOS:** `~/Library/Application Support/Luvio` (`.env` stored inside this folder)
- **Linux:** Jobs in `${XDG_DATA_HOME:-~/.local/share}/luvio`, config (`.env`) in `${XDG_CONFIG_HOME:-~/.config}/luvio/.env`

On POSIX systems (macOS/Linux), newly written `.env` files use restrictive owner-only permissions (`0600`). Environment variables set in your shell or OS still take precedence over `.env`.

Standalone CLI and Web Studio runs from source continue to use `.dub` and the repository `.env` by default.

## Smoke Test (Headless CI Check)

CI executes the built executable with `--smoke-test` to verify:
- Required static assets exist and are served with HTTP 200.
- `GET /api/jobs` returns HTTP 200.
- `ffmpeg` and `ffprobe` are discoverable from the packaged bundle.
- The backend event loop, HTTP server, and `DesktopShutdownCoordinator` shut down cleanly.

This does **not** test native window rendering, dialogs, downloads, or video playback.

## Known Limitations

- **Unsigned artifacts:** Windows SmartScreen and macOS Gatekeeper warnings are expected until code signing and notarization are added in a separate phase.
- **macOS architecture:** `macos-latest` builds a single native architecture (currently `arm64`), **not** a universal binary.
- **FFmpeg dynamic libraries (macOS/Linux):** Copying `ffmpeg`/`ffprobe` from Homebrew or `apt` may reference host shared libraries; if a clean machine lacks those libraries, install `ffmpeg` via your package manager so the `PATH` fallback is used.
- **Upstream `pywebview 6.2.1` Cocoa behavior:**
  - `create_confirmation_dialog()` discards the supplied dialog title.
  - Download delegates assume `NSSearchPathForDirectoriesInDomains(NSDownloadsDirectory, ...)` is non-empty.
- **Linux GStreamer codecs:** H.264/AAC MP4 playback in WebKitGTK requires `gstreamer1.0-plugins-bad` and `gstreamer1.0-libav`.
- **Native file picker fallback:** In frozen builds, `app/studio/dialog.py` never relaunches `sys.executable -c`. It delegates to an active pywebview window when available, or returns an actionable message pointing users to the browser upload button.

## Reporting Installation or Runtime Failures

When reporting an issue, please include:
1. Platform, OS version, and CPU architecture.
2. Contents of `build-metadata-<platform>-<arch>.json`.
3. Exact steps taken and any error message or screenshot.
4. Output of running the executable with `--smoke-test --smoke-report smoke.json` (if startup fails).

## Automated GitHub Releases (Draft Releases)

In addition to branch-level testing builds (`desktop-package.yml`), Luvio provides a dedicated release workflow at [`.github/workflows/desktop-release.yml`](../.github/workflows/desktop-release.yml) that builds all three desktop packages and creates a **GitHub Draft Release** — never publishing automatically.

### Supported Release Matrix

| Platform | Runner | Architecture | Release Package | Checksum & Metadata |
| --- | --- | --- | --- | --- |
| Windows | `windows-latest` | `x64` | `Luvio-windows-x64.zip` | `Luvio-windows-x64.zip.sha256`, `build-metadata-windows-x64.json` |
| Linux | `ubuntu-latest` | `x64` | `Luvio-linux-x64.tar.gz` | `Luvio-linux-x64.tar.gz.sha256`, `build-metadata-linux-x64.json` |
| macOS | `macos-latest` | `arm64` (Apple Silicon only, **not** universal) | `Luvio-macos-arm64.zip` | `Luvio-macos-arm64.zip.sha256`, `build-metadata-macos-arm64.json` |

### Version Source & Validation

- The canonical application version is `[project].version` in `pyproject.toml`.
- `packaging/luvio.spec` also sets `CFBundleShortVersionString` and `CFBundleVersion` for the macOS app bundle `Info.plist`.
- The release workflow validates that the pushed Git tag matches `v<pyproject_version>` (for example, `v0.1.0`) and that both macOS `Info.plist` version keys match `pyproject.toml`. It does **not** modify version files automatically.

### Creating a Version Tag & Triggering a Release

1. Update the version in `pyproject.toml` and `packaging/luvio.spec` (if bumping) and commit/push to `main`.
2. Create an annotated version tag pointing to the intended commit:
   ```bash
   git tag -a v0.1.0 -m "Luvio Desktop v0.1.0"
   git push origin v0.1.0
   ```
3. Pushing a tag matching `v*` automatically triggers **Actions → Desktop Release**. Ordinary branch pushes do **not** trigger releases.
4. *(Manual rerun / dispatch)* You can also run **Actions → Desktop Release → Run workflow** and supply an **existing** `v*` tag name in the `tag` input. Invalid or nonexistent tags are rejected.

### Inspecting Build Results

1. Open **Actions → Desktop Release** and select the run for your tag.
2. Verify that all jobs succeeded:
   - `Validate Tag & Version`
   - `Windows (x64)`
   - `Linux (x64)`
   - `macOS (arm64)`
   - `Create GitHub Draft Release`
3. Check each job's **Summary** for archive size, SHA-256 digest, Python/PyInstaller/FFmpeg versions, and headless smoke-test status.
4. The Draft Release is created **only** after all three platform builds and smoke tests succeed. If a **published** release already exists for that tag, the workflow fails without modifying it. If a **Draft Release** already exists, rerunning safely updates its assets (`--clobber`) and notes.

### Verifying Downloaded Release Checksums

Download the package and matching `.sha256` file from the Draft Release and verify:

- **Windows (PowerShell):**
  ```powershell
  Get-FileHash .\Luvio-windows-x64.zip -Algorithm SHA256
  Get-Content .\Luvio-windows-x64.zip.sha256
  ```
- **macOS:**
  ```bash
  shasum -a 256 -c Luvio-macos-arm64.zip.sha256
  ```
- **Linux:**
  ```bash
  sha256sum -c Luvio-linux-x64.tar.gz.sha256
  ```

### Reviewing & Publishing a Draft Release

1. Open **Releases** on GitHub and open the new **Draft** release for the tag.
2. Confirm all 9 assets are attached (3 packages, 3 `.sha256` files, 3 `build-metadata-*.json` files).
3. Review the generated release notes and confirm the unsigned-binary disclosures and platform prerequisites are accurate.
4. Perform any desired manual GUI verification on target platforms (CI performs headless smoke tests only; native installation has not been automatically validated on every platform).
5. When satisfied, click **Publish release** manually.

### Release Caveats

- All release binaries are currently **unsigned** (and macOS builds are **not notarized**). Expect Windows SmartScreen and macOS Gatekeeper warnings.
- macOS builds target **Apple Silicon (`arm64`) only** — Intel and universal binaries are not supported.
- No API keys or secrets are embedded in release archives.
