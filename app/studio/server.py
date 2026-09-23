"""Local HTTP Server for youtube-dub Web Studio.

Uses standard library http.server, binding strictly to 127.0.0.1.
Routes requests cleanly between /static, /api, and (in Phase 2) /media.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.studio.application import StudioApplication, StudioJobRequest

logger = logging.getLogger("app.studio.server")
STATIC_DIR = Path(__file__).resolve().parent / "static"


def pick_file_dialog() -> str | None:
    """Open native OS file picker via Tkinter in a standalone window."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        file_path = filedialog.askopenfilename(
            title="Select Video File for Dubbing",
            filetypes=[
                ("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.ts"),
                ("All files", "*.*"),
            ],
        )
        root.destroy()
        return file_path if file_path else None
    except Exception as exc:
        logger.warning("Tkinter file dialog failed: %s", exc)
        return None


class StudioRequestHandler(SimpleHTTPRequestHandler):
    """HTTP handler routing API, static assets, and media streaming."""

    studio_app: StudioApplication

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("%s - - [%s] %s", self.address_string(), self.log_date_time_string(), format % args)

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1:8765")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _send_error_json(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
        self._send_json({"error": message, "status": status}, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        return json.loads(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1:8765")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # Root redirect
        if path in ("", "/"):
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/static/index.html")
            self.end_headers()
            return

        # Static assets
        if path.startswith("/static/"):
            rel_file = path[len("/static/"):]
            target = (STATIC_DIR / rel_file).resolve()
            if not str(target).startswith(str(STATIC_DIR)) or not target.is_file():
                self._send_error_json("Static file not found", HTTPStatus.NOT_FOUND)
                return
            self._serve_static_file(target)
            return

        # API routes
        if path == "/api/jobs":
            try:
                jobs = self.studio_app.list_jobs()
                self._send_json({"jobs": jobs})
            except Exception as exc:
                logger.exception("Error listing jobs: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path.startswith("/api/jobs/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3:  # /api/jobs/<job_id>
                job_id = parts[2]
                try:
                    status = self.studio_app.get_status(job_id)
                    self._send_json({"job": status})
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    logger.exception("Error getting job status for %s: %s", job_id, exc)
                    self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if len(parts) == 4 and parts[3] == "segments":  # /api/jobs/<job_id>/segments
                job_id = parts[2]
                try:
                    segments = self.studio_app.get_segments(job_id)
                    self._send_json({"job_id": job_id, "segments": segments})
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                return

        if path == "/api/inspect":
            target_path = query.get("path", [""])[0]
            if not target_path:
                self._send_error_json("Missing 'path' query parameter")
                return
            try:
                inspection = self.studio_app.inspect_media(target_path)
                self._send_json(inspection)
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), HTTPStatus.NOT_FOUND)
            except Exception as exc:
                logger.exception("Media inspection failed: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            return

        self._send_error_json("Endpoint not found", HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/pick-file":
            selected = pick_file_dialog()
            self._send_json({"path": selected})
            return

        if path == "/api/jobs":
            try:
                body = self._read_json_body()
                input_path = body.get("input_path")
                if not input_path:
                    self._send_error_json("Missing 'input_path' in request body")
                    return

                req = StudioJobRequest(
                    input_path=input_path,
                    output_path=body.get("output_path"),
                    job_id=body.get("job_id"),
                    voice=body.get("voice", "fa-narrator-01"),
                    gender=body.get("gender", "auto"),
                    context=body.get("context", "auto"),
                    vocal_removal=body.get("vocal_removal", "auto"),
                    mute_speech=bool(body.get("mute_speech", False)),
                    tts_strategy=body.get("tts_strategy", "balanced"),
                    bed_db=float(body.get("bed_db", -28.0)),
                    dialogue_db=float(body.get("dialogue_db", 4.0)),
                    resume=bool(body.get("resume", False)),
                    force_stage=body.get("force_stage"),
                    translation_model=body.get("translation_model"),
                    transcribe_model=body.get("transcribe_model"),
                    tts_model=body.get("tts_model"),
                    repair_model=body.get("repair_model"),
                )
                status = self.studio_app.start_job(req)
                self._send_json({"status": "started", "job": status}, status=HTTPStatus.ACCEPTED)
            except Exception as exc:
                logger.exception("Failed to start job: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/jobs/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[3] == "cancel":
                job_id = parts[2]
                success = self.studio_app.cancel_job(job_id)
                self._send_json({"cancelled": success, "job_id": job_id})
                return

            if len(parts) == 4 and parts[3] == "resume":
                job_id = parts[2]
                body = self._read_json_body()
                try:
                    status = self.studio_app.resume_job(
                        job_id, force_stage=body.get("force_stage")
                    )
                    self._send_json({"status": "resumed", "job": status}, status=HTTPStatus.ACCEPTED)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 5 and parts[3] == "segments":  # /api/jobs/<job_id>/segments/<seg_id>
                job_id = parts[2]
                segment_id = parts[4]
                body = self._read_json_body()
                target_text = body.get("target_text")
                if target_text is None:
                    self._send_error_json("Missing 'target_text'")
                    return
                try:
                    ok = self.studio_app.update_segment_text(job_id, segment_id, target_text)
                    self._send_json({"updated": ok, "job_id": job_id, "segment_id": segment_id})
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

        self._send_error_json("Endpoint not found", HTTPStatus.NOT_FOUND)

    def _serve_static_file(self, target: Path) -> None:
        mime, _ = mimetypes.guess_type(str(target))
        mime = mime or "application/octet-stream"
        data = target.read_bytes()

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


def create_server(
    app: StudioApplication, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    """Create the ThreadingHTTPServer wired to StudioApplication."""

    class Handler(StudioRequestHandler):
        studio_app = app

    server = ThreadingHTTPServer((host, port), Handler)
    return server


def run_studio_server(
    port: int = 8765,
    base_dir: Path | str | None = None,
    open_browser: bool = True,
) -> None:
    """Run the Studio Web server with main-thread asyncio event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    studio_app = StudioApplication(base_dir=base_dir, loop=loop)

    server = create_server(studio_app, host="127.0.0.1", port=port)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    url = f"http://127.0.0.1:{port}"
    print(f"\n=======================================================")
    print(f"  [Studio] youtube-dub Local Web Studio running at: {url}")
    print(f"  Press Ctrl+C to stop.")
    print(f"=======================================================\n")

    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass

    try:
        loop.run_forever()
    except (KeyboardInterrupt, SystemExit):
        print("\nShutting down Studio server...")
    finally:
        server.shutdown()
        server.server_close()
        loop.close()
