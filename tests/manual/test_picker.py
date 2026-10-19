"""Manual/interactive test script for GUI file dialog.

NOTE: This is a manual test script, not intended to be run by pytest.
Run manually with: python tests/manual/test_picker.py
"""

import threading
import sys
import traceback


def run():
    try:
        import tkinter as tk
        from tkinter import filedialog

        print("Thread ID:", threading.get_ident())
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        print("Root created")
        # Don't actually wait for dialog in automated test, just verify root creation & destroy
        root.destroy()
        print("Root destroyed successfully")
    except Exception as e:
        print("Error in thread:", e)
        traceback.print_exc()


if __name__ == "__main__":
    t = threading.Thread(target=run)
    t.start()
    t.join()
