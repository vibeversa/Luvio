"""Manual/interactive test script for subprocess GUI file dialog.

NOTE: This is a manual test script, not intended to be run by pytest.
Run manually with: python tests/manual/test_subprocess_picker.py
"""

import json
import subprocess
import sys


def pick_file_subprocess():
    code = """
import tkinter as tk
from tkinter import filedialog
import json
import sys

try:
    root = tk.Tk()
    root.withdraw()
    root.wm_attributes("-topmost", 1)
    file_path = filedialog.askopenfilename(
        title="Select Video File for Dubbing",
        filetypes=[
            ("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.ts"),
            ("All files", "*.*"),
        ],
    )
    root.destroy()
    print(json.dumps({"path": file_path if file_path else None}))
except Exception as e:
    print(json.dumps({"error": str(e), "path": None}))
"""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        return data.get("path")
    except Exception as e:
        print("Subprocess picker failed:", e)
        return None


if __name__ == "__main__":
    print("Testing pick_file_subprocess import only")
