"""Native OS file picker dialog helper.

Runs Tkinter in an isolated subprocess so the HTTP server main/worker threads
never touch the Tkinter event loop directly on Windows.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

logger = logging.getLogger("app.studio.dialog")

PICK_FILE_TIMEOUT_S = 120

_PICKER_SUBPROCESS_CODE = """
import json
try:
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    try:
        root.withdraw()
        try:
            root.wm_attributes("-topmost", 1)
        except Exception:
            pass
        try:
            root.update()
        except Exception:
            pass
        file_path = filedialog.askopenfilename(
            title="Select Video File for Dubbing",
            filetypes=[
                ("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.ts"),
                ("All files", "*.*"),
            ],
        )
        print(json.dumps({"path": file_path if file_path else None}))
    finally:
        try:
            root.destroy()
        except Exception:
            pass
except Exception as e:
    print(json.dumps({"path": None, "error": str(e)}))
"""


def _pick_file_frozen() -> tuple[str | None, str | None]:
    """Open a file picker when running inside a frozen executable.

    Never invokes ``[sys.executable, "-c", ...]`` because ``sys.executable``
    points to the packaged application binary rather than a Python interpreter.
    """
    webview_mod = sys.modules.get("webview")
    windows = getattr(webview_mod, "windows", None) if webview_mod is not None else None
    file_dialog = getattr(webview_mod, "FileDialog", None) if webview_mod is not None else None
    if windows and file_dialog is not None:
        window = windows[0]
        try:
            selected = window.create_file_dialog(
                file_dialog.OPEN,
                allow_multiple=False,
                file_types=(
                    "Video files (*.mp4;*.mkv;*.mov;*.avi;*.webm;*.ts)",
                    "All files (*.*)",
                ),
            )
            if selected:
                first = selected[0] if isinstance(selected, (list, tuple)) else selected
                return (str(first) if first else None), None
            return None, None
        except Exception as exc:
            logger.warning("Frozen file picker dialog failed: %s", exc)
            return None, f"Could not open file picker: {exc}"

    return (
        None,
        "Native file picker subprocess is unavailable in the packaged desktop build. "
        "Use the browser file upload button or drag-and-drop instead.",
    )


def pick_file_dialog_detailed(timeout: int = PICK_FILE_TIMEOUT_S) -> tuple[str | None, str | None]:
    """Open native OS file picker in a helper subprocess.

    Tkinter must run on a process main thread; calling ``tk.Tk()`` directly
    from a worker thread hangs or raises on Windows. Running it in a
    short-lived subprocess isolates the event loop.

    In a frozen bundle (e.g. PyInstaller), ``sys.executable`` is the packaged
    app itself, so this delegates to :func:`_pick_file_frozen` instead of
    relaunching the executable with ``-c``.

    Returns ``(path, error)`` where ``path`` is the selected file (or None
    when the user cancelled) and ``error`` is a human-readable message when
    the dialog itself could not be shown.
    """
    if getattr(sys, "frozen", False):
        return _pick_file_frozen()

    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PICKER_SUBPROCESS_CODE],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"File dialog timed out after {timeout}s (no file selected)"
    except Exception as exc:
        logger.warning("File picker subprocess failed: %s", exc)
        return None, f"Could not launch file picker: {exc}"

    stdout = (proc.stdout or "").strip()
    if stdout:
        try:
            last_line = [ln for ln in stdout.splitlines() if ln.strip()][-1]
            data = json.loads(last_line)
        except Exception as exc:
            logger.warning("File picker returned unparseable output: %s", exc)
            return None, f"File picker returned unreadable output: {exc}"
        if data.get("error"):
            logger.warning("File picker dialog failed: %s", data["error"])
            return None, str(data["error"])
        picked = data.get("path")
        return (picked if picked else None), None

    stderr = (proc.stderr or "").strip()
    detail = stderr[-500:] if stderr else f"picker exited with code {proc.returncode}"
    logger.warning("File picker produced no output: %s", detail)
    return None, f"Could not open file picker ({detail})"


def pick_file_dialog() -> str | None:
    """Open native OS file picker via Tkinter in a helper subprocess."""
    selected, _ = pick_file_dialog_detailed()
    return selected
