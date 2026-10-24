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


def pick_file_dialog_detailed(timeout: int = PICK_FILE_TIMEOUT_S) -> tuple[str | None, str | None]:
    """Open native OS file picker in a helper subprocess.

    Tkinter must run on a process main thread; calling ``tk.Tk()`` directly
    from a worker thread hangs or raises on Windows. Running it in a
    short-lived subprocess isolates the event loop.

    Returns ``(path, error)`` where ``path`` is the selected file (or None
    when the user cancelled) and ``error`` is a human-readable message when
    the dialog itself could not be shown.
    """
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
