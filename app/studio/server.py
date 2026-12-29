"""Local HTTP Server for Luvio Web Studio.

Uses standard library http.server, binding strictly to 127.0.0.1.
Routes requests cleanly between /static, /api, and (in Phase 2) /media.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import mimetypes
import queue
import re
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.errors import ConfigurationError
from app.studio.application import RERUNNABLE_PARAMS, StudioApplication, StudioJobRequest

#: Body keys `POST /api/jobs/<id>/rerun` accepts as parameter overrides. Anything
#: else in the body is ignored, and `plan_rerun` rejects the unknown rest.
RERUN_PARAM_KEYS = frozenset(RERUNNABLE_PARAMS)

logger = logging.getLogger("app.studio.server")


def _resolve_static_dir() -> Path:
    """Resolve the static asset directory in both source and frozen builds."""
    if getattr(sys, "frozen", False):
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        candidate = bundle_root / "app" / "studio" / "static"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "static"


STATIC_DIR = _resolve_static_dir()

UPLOAD_DIR_NAME = "uploads"
UPLOAD_CHUNK_SIZE = 64 * 1024
UPLOAD_MAX_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB guard against absurd uploads

# ---- delete confirmation -------------------------------------------------
#
# Delete is the only irreversible action the Studio exposes. `delete_job()`
# hard-unlinks the job directory, the source video and the rendered output via
# `Path.unlink()`: no Recycle Bin, no undo, and the work it destroys is paid API
# spend plus manual QA decisions that cannot be reconstructed. The browser-side
# type-to-confirm panel and scripts/studio_destructive_guard.js both protect
# *one* caller (a person clicking the button, a scripted check in a browser).
# Neither protects the endpoint itself, so `curl -X DELETE` or a re-run of the
# pattern that actually destroyed a real job would still land unguarded.
#
# So the endpoint demands proof of intent: the caller must echo the job id
# back in the `confirm` query parameter. A delete request without it is
# rejected before the job directory is even looked at, which also means an
# unconfirmed caller cannot use the response to probe for a job's existence.
#
# Cancel is deliberately NOT gated: stopping a pipeline leaves every completed
# stage cached on disk and the job resumable, so the friction is not warranted.
DELETE_CONFIRM_PARAM = "confirm"


def raw_query_param(query: str, name: str) -> str | None:
    """Return one query parameter: percent-decoded, but *not* plus-folded.

    `parse_qs`/`parse_qsl` turn "+" into a space. That is the HTML form-data
    convention and is convenient there, but it means the value received is not
    necessarily the value sent. For a confirmation this matters less for
    exploitability than for truthfulness: the rule is an exact echo of a job id
    the caller already put in the URL, so folding does not let a *different*
    job be deleted — it makes what the server compares diverge from what the
    caller believes it wrote, and makes an audit line ambiguous. So "+" is
    always a literal plus and a space must be written "%20", which is exactly
    what the client's `encodeURIComponent` emits. One encoding, no ambiguity.

    Returns None when the parameter is absent, and "" when present-but-empty —
    the two are distinguished because an empty confirmation must be reported as
    a mismatch, not as a missing field.
    """
    for chunk in (query or "").split("&"):
        if not chunk:
            continue
        key, sep, value = chunk.partition("=")
        if urllib.parse.unquote(key) != name:
            continue
        return urllib.parse.unquote(value) if sep else ""
    return None


def delete_confirmation_matches(supplied: str | None, job_id: str) -> bool:
    """Strict exact-match test for a delete confirmation.

    Mirrors the browser-side rule in
    `app/studio/static/studio_delete_confirm.js` exactly: no trimming, no case
    folding, no prefix matching. The two must stay in step, because the client
    sends what the user typed and the server decides what actually deletes —
    a server that was looser would silently accept confirmations the UI
    deliberately refused.
    """
    if not isinstance(supplied, str):
        return False
    return supplied == job_id


def sanitize_upload_filename(raw: str | None) -> str:
    """Return a safe basename for an uploaded file (no directories, no reserved chars)."""
    name = Path(raw or "").name.strip()
    if not name or name in (".", ".."):
        name = "upload.mp4"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(" .")
    if not name or name in (".", ".."):
        name = "upload.mp4"
    # Keep filenames bounded while preserving the extension.
    if len(name) > 128:
        suffix = Path(name).suffix[:16]
        stem = Path(name).stem[: 128 - len(suffix)]
        name = f"{stem}{suffix}"
    return name


def unique_upload_path(upload_dir: Path, filename: str) -> Path:
    """Resolve a non-colliding destination inside upload_dir."""
    candidate = upload_dir / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        numbered = upload_dir / f"{stem}_{counter}{suffix}"
        if not numbered.exists():
            return numbered
        counter += 1


def verify_host_and_origin(
    headers: Any,
    server_address: tuple[str, int],
) -> tuple[bool, str | None, str | None]:
    """Verify Host and Origin headers for DNS-rebinding and CSRF protection.

    Allowed hosts are loopback names (127.0.0.1, localhost, [::1]) plus the actual
    bind address, each with the server port (or without port if server_port is 80).
    Origin header, if present, must be 'http://' plus an allowed host.
    Missing Origin is allowed (for curl, scripts, tests, same-origin requests).

    Returns:
        (allowed, error_message, error_code)
    """
    bind_host = str(server_address[0])
    server_port = int(server_address[1])

    allowed_hosts: set[str] = {
        f"127.0.0.1:{server_port}",
        f"localhost:{server_port}",
        f"[::1]:{server_port}",
    }
    if bind_host and bind_host not in ("0.0.0.0", "::", ""):
        allowed_hosts.add(f"{bind_host}:{server_port}")
        if server_port == 80:
            allowed_hosts.add(bind_host)

    if server_port == 80:
        allowed_hosts.update({"127.0.0.1", "localhost", "[::1]"})

    # 1. Validate Host header
    raw_host = headers.get("Host") if hasattr(headers, "get") else None
    host_header = (raw_host or "").strip().lower()
    if not host_header or host_header not in allowed_hosts:
        return False, f"Forbidden: invalid Host header {raw_host!r}", "forbidden_host"

    # 2. Validate Origin header if present
    raw_origin = headers.get("Origin") if hasattr(headers, "get") else None
    origin_header = (raw_origin or "").strip()
    if origin_header:
        allowed_origins = {f"http://{h}" for h in allowed_hosts}
        if origin_header.lower() not in allowed_origins:
            return False, f"Forbidden: invalid Origin header {raw_origin!r}", "forbidden_origin"

    return True, None, None


class ShutdownGate:
    """Thread-safe admission gate for mutating and subprocess-spawning HTTP routes.

    Invariants:
    - try_enter() checks _closing and increments _in_flight atomically.
    - Every successful try_enter() MUST be paired with one exit() in a finally block.
    - wait_drained() returns True only when _in_flight == 0 while closed.
    - reopen() is valid only before any destructive shutdown action begins.
    - No lock is ever held across file I/O, network I/O, or subprocess execution.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closing = False
        self._in_flight = 0

    def try_enter(self) -> bool:
        with self._lock:
            if self._closing:
                return False
            self._in_flight += 1
            return True

    def exit(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1
            if self._closing and self._in_flight == 0:
                self._cond.notify_all()

    def close(self) -> None:
        with self._lock:
            self._closing = True
            if self._in_flight == 0:
                self._cond.notify_all()

    def reopen(self) -> None:
        with self._lock:
            self._closing = False
            self._cond.notify_all()

    def wait_drained(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    @property
    def is_closing(self) -> bool:
        with self._lock:
            return self._closing

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


class StudioRequestHandler(SimpleHTTPRequestHandler):
    """HTTP handler routing API, static assets, and media streaming."""

    studio_app: StudioApplication
    shutdown_gate: ShutdownGate | None = None
    sse_stop: threading.Event | None = None
    allow_http_shutdown: bool = True

    def _enter_shutdown_gate(self) -> bool:
        gate = self.shutdown_gate
        if gate is None:
            return True
        if gate.try_enter():
            return True
        self._send_error_json(
            "Server is shutting down",
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            code="server_shutting_down",
        )
        return False

    def _exit_shutdown_gate(self) -> None:
        gate = self.shutdown_gate
        if gate is not None:
            gate.exit()

    def _check_host_and_origin(self) -> bool:
        server_addr = getattr(self.server, "server_address", ("127.0.0.1", 8765))
        allowed, msg, code = verify_host_and_origin(self.headers, server_addr)
        if not allowed:
            self._send_error_json(msg or "Forbidden", status=HTTPStatus.FORBIDDEN, code=code)
            return False
        return True

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("%s - - [%s] %s", self.address_string(), self.log_date_time_string(), format % args)

    def _allowed_origin_header(self) -> str | None:
        raw_origin = self.headers.get("Origin") if hasattr(self.headers, "get") else None
        origin = (raw_origin or "").strip()
        if not origin:
            return None
        server_addr = getattr(self.server, "server_address", ("127.0.0.1", 8765))
        allowed, _msg, _code = verify_host_and_origin(self.headers, server_addr)
        if not allowed:
            return None
        return origin

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        allowed_origin = self._allowed_origin_header()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Vary", "Origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _send_error_json(
        self,
        message: str,
        status: int = HTTPStatus.BAD_REQUEST,
        code: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"error": message, "status": int(status)}
        if code:
            payload["code"] = code
        self._send_json(payload, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        return json.loads(raw)

    def _require_delete_confirmation(self, job_id: str, query: str) -> bool:
        """Gate an irreversible delete behind an exact echo of the job id.

        Returns True when the caller may proceed. On refusal it writes the 4xx
        response itself and returns False, so no delete route can forget to
        call it before reaching `delete_job()`.

        The check runs before the job is looked up, so a caller that has not
        confirmed anything learns nothing about which jobs exist.
        """
        supplied = raw_query_param(query, DELETE_CONFIRM_PARAM)
        example = f"{DELETE_CONFIRM_PARAM}=<job id>"

        if supplied is None:
            self._send_json(
                {
                    "error": (
                        f"Deleting a job is irreversible and requires confirmation. "
                        f"Send the exact job id in the '{DELETE_CONFIRM_PARAM}' query "
                        f"parameter, e.g. ?{example}. Job id: {job_id!r}. "
                        f"Cancel (POST /api/jobs/<id>/cancel) needs no confirmation "
                        f"because it keeps every completed stage."
                    ),
                    "status": int(HTTPStatus.BAD_REQUEST),
                    "code": "delete_confirmation_required",
                    "parameter": DELETE_CONFIRM_PARAM,
                    "expected": job_id,
                },
                status=HTTPStatus.BAD_REQUEST,
            )
            return False

        if not delete_confirmation_matches(supplied, job_id):
            self._send_json(
                {
                    "error": (
                        f"Delete confirmation does not match. The '{DELETE_CONFIRM_PARAM}' "
                        f"value must equal the job id character for character — no "
                        f"trimming, no case folding. Expected {job_id!r}, got {supplied!r}."
                    ),
                    "status": int(HTTPStatus.BAD_REQUEST),
                    "code": "delete_confirmation_mismatch",
                    "parameter": DELETE_CONFIRM_PARAM,
                    "expected": job_id,
                },
                status=HTTPStatus.BAD_REQUEST,
            )
            return False

        logger.info("Delete confirmed for job %r (confirmation verified server-side)", job_id)
        return True

    def do_OPTIONS(self) -> None:
        if not self._check_host_and_origin():
            return
        allowed_origin = self._allowed_origin_header()
        self.send_response(HTTPStatus.NO_CONTENT)
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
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
            rel_file = path[len("/static/") :]
            target = (STATIC_DIR / rel_file).resolve()
            if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
                self._send_error_json("Static file not found", HTTPStatus.NOT_FOUND)
                return
            self._serve_static_file(target)
            return

        if path.startswith("/api/") or path.startswith("/media/"):
            if not self._check_host_and_origin():
                return

        # API routes
        if path == "/api/voices":
            try:
                voices = self.studio_app.list_voices()
                self._send_json({"voices": voices})
            except Exception as exc:
                logger.exception("Error listing voices: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/jobs":
            try:
                jobs = self.studio_app.list_jobs()
                self._send_json({"jobs": jobs})
            except Exception as exc:
                logger.exception("Error listing jobs: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path.startswith("/api/jobs/"):
            parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
            if len(parts) == 4 and parts[3] == "validate":  # /api/jobs/<job_id>/validate
                job_id = parts[2]
                try:
                    report = self.studio_app.validate_job(job_id)
                    self._send_json(report.to_dict(), status=HTTPStatus.OK)
                except Exception as exc:
                    logger.exception("Error validating job %s: %s", job_id, exc)
                    self._send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR, code="validate_failed")
                return

            if len(parts) == 3:  # /api/jobs/<job_id>
                job_id = parts[2]
                try:
                    status = self.studio_app.get_status(job_id)
                    self._send_json({"job": status})
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    logger.exception("Error getting job status for %s: %s", job_id, exc)
                    self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if len(parts) == 4 and parts[3] == "segments":  # /api/jobs/<job_id>/segments
                job_id = parts[2]
                try:
                    segments = self.studio_app.get_segments(job_id)
                    self._send_json({"job_id": job_id, "segments": segments})
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if (
                len(parts) == 6 and parts[3] == "segments" and parts[5] == "impact"
            ):  # /api/jobs/<job_id>/segments/<seg_id>/impact
                job_id = parts[2]
                segment_id = parts[4]
                try:
                    impact = self.studio_app.get_segment_chunk_impact(job_id, segment_id)
                    self._send_json(impact)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "events":  # /api/jobs/<job_id>/events (SSE)
                job_id = parts[2]
                self._handle_sse(job_id)
                return

        if path.startswith("/media/"):
            # /media/<job_id>/<artifact_key...>
            parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
            if len(parts) == 2:
                # /media/<job_id> defaults to final video
                self._serve_media(parts[1], "final")
                return
            elif len(parts) >= 3:
                job_id = parts[1]
                artifact_key = "/".join(parts[2:])
                if artifact_key.strip("/") == "thumbnail":
                    if not self._enter_shutdown_gate():
                        return
                    try:
                        self._serve_media(job_id, artifact_key)
                    finally:
                        self._exit_shutdown_gate()
                    return
                self._serve_media(job_id, artifact_key)
                return

        if path == "/api/config":
            try:
                self._send_json({"settings": self.studio_app.get_settings()})
            except Exception as exc:
                logger.exception("Error reading settings: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/config/api-key":
            try:
                self._send_json({"api_key": self.studio_app.get_api_key_status()})
            except Exception as exc:
                logger.exception("Error reading API key status: %s", exc)
                self._send_error_json("Could not read API key status", HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/inspect":
            if not self._enter_shutdown_gate():
                return
            try:
                target_path = query.get("path", [""])[0]
                pipeline_mode = query.get("pipeline_mode", ["regular"])[0]
                if not target_path:
                    self._send_error_json("Missing 'path' query parameter")
                    return
                try:
                    inspection = self.studio_app.inspect_media(target_path, pipeline_mode=pipeline_mode)
                    self._send_json(inspection)
                except FileNotFoundError as exc:
                    self._send_error_json(str(exc), HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    logger.exception("Media inspection failed: %s", exc)
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            finally:
                self._exit_shutdown_gate()
            return

        self._send_error_json("Endpoint not found", HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        if not self._check_host_and_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/jobs/"):
            parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
            if len(parts) == 3:  # DELETE /api/jobs/<job_id>?confirm=<job_id>
                if not self._enter_shutdown_gate():
                    return
                try:
                    job_id = parts[2]
                    if not self._require_delete_confirmation(job_id, parsed.query):
                        return
                    try:
                        deleted_info = self.studio_app.delete_job(job_id)
                        self._send_json({"deleted": True, "job_id": job_id, "details": deleted_info})
                    except FileNotFoundError:
                        self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                    except ValueError as exc:
                        self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                    except Exception as exc:
                        logger.exception("Error deleting job %s: %s", job_id, exc)
                        self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                finally:
                    self._exit_shutdown_gate()
                return

        self._send_error_json("Endpoint not found", HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._check_host_and_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # Only /api/shutdown bypasses the admission gate; all state-mutating routes
        # (including pause/cancel) must drain before the final active-job snapshot.
        # DesktopShutdownCoordinator calls StudioApplication.pause_job() directly
        # in Python, never over HTTP, so gating these routes cannot deadlock.
        if path != "/api/shutdown":
            if not self._enter_shutdown_gate():
                return
            try:
                self._do_POST_gated(parsed, path, query)
            finally:
                self._exit_shutdown_gate()
            return

        self._do_POST_gated(parsed, path, query)

    def _do_POST_gated(self, parsed: urllib.parse.ParseResult, path: str, query: dict[str, list[str]]) -> None:

        if path == "/api/upload":
            self._handle_upload(query)
            return

        if path == "/api/jobs":
            try:
                body = self._read_json_body()
                input_path = body.get("input_path")
                source_url = body.get("source_url")

                if not input_path and not source_url:
                    self._send_error_json(
                        "Must provide exactly one of 'input_path' or 'source_url'",
                        status=HTTPStatus.BAD_REQUEST,
                        code="missing_source",
                    )
                    return

                if input_path and source_url:
                    self._send_error_json(
                        "Cannot provide both 'input_path' and 'source_url'",
                        status=HTTPStatus.BAD_REQUEST,
                        code="conflicting_sources",
                    )
                    return

                req = StudioJobRequest(
                    input_path=input_path,
                    source_url=source_url,
                    output_path=body.get("output_path"),
                    job_id=body.get("job_id"),
                    source_language=body.get("source_language", "auto"),
                    target_language=body.get("target_language", "fa"),
                    pipeline_mode=body.get("pipeline_mode", "regular"),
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
                    gemini_model=body.get("gemini_model"),
                    translation_model=body.get("translation_model"),
                    transcribe_model=body.get("transcribe_model"),
                    tts_model=body.get("tts_model"),
                    repair_model=body.get("repair_model"),
                    cookies_path=body.get("cookies_path"),
                    cookies_from_browser=body.get("cookies_from_browser"),
                )
                status = self.studio_app.start_job(req)
                self._send_json({"status": "started", "job": status}, status=HTTPStatus.ACCEPTED)
            except Exception as exc:
                logger.exception("Failed to start job: %s", exc)
                code = getattr(exc, "code", "start_job_failed")
                if isinstance(code, str):
                    code = code.lower()
                raw_msg = str(exc)
                msg = self.studio_app.scrub_text(raw_msg) if hasattr(self.studio_app, "scrub_text") else raw_msg
                self._send_error_json(msg, status=HTTPStatus.BAD_REQUEST, code=code)
            return

        if path.startswith("/api/jobs/"):
            parts = [urllib.parse.unquote(p) for p in path.split("/") if p]
            if len(parts) == 4 and parts[3] == "pause":
                job_id = parts[2]
                success = self.studio_app.pause_job(job_id)
                self._send_json({"paused": success, "job_id": job_id})
                return

            if len(parts) == 4 and parts[3] == "cancel":
                job_id = parts[2]
                success = self.studio_app.cancel_job(job_id)
                self._send_json({"cancelled": success, "job_id": job_id})
                return

            if len(parts) == 4 and parts[3] == "resume":
                job_id = parts[2]
                body = self._read_json_body()
                try:
                    status = self.studio_app.resume_job(job_id, force_stage=body.get("force_stage"))
                    self._send_json({"status": "resumed", "job": status}, status=HTTPStatus.ACCEPTED)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "duplicate-preview":
                # Read-only. Mirrors rerun-preview: the UI shows which stages
                # survive and what the new job will be called before anything
                # is copied, because a duplicate also forks the media paths.
                job_id = parts[2]
                body = self._read_json_body()
                overrides = {k: body[k] for k in RERUN_PARAM_KEYS if k in body}
                try:
                    self._send_json(
                        self.studio_app.preview_duplicate(
                            job_id,
                            overrides,
                            from_stage=body.get("from_stage"),
                            new_job_id=body.get("new_job_id"),
                        )
                    )
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "duplicate":
                # Forks into a new job; the original is never written to. Like
                # re-run this is recoverable — the copy's stages are rebuilt
                # from the cached artifacts it inherited — so no `confirm` gate.
                job_id = parts[2]
                body = self._read_json_body()
                overrides = {k: body[k] for k in RERUN_PARAM_KEYS if k in body}
                try:
                    result = self.studio_app.duplicate_job(
                        job_id,
                        overrides,
                        from_stage=body.get("from_stage"),
                        new_job_id=body.get("new_job_id"),
                    )
                    self._send_json(result, status=HTTPStatus.ACCEPTED)
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    logger.exception("Failed to duplicate job %s: %s", job_id, exc)
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "rerun-preview":
                # Read-only. The UI shows "these stages are reused, these are
                # redone" before the user commits, so the param -> stage policy
                # stays in one place instead of being mirrored in JavaScript.
                job_id = parts[2]
                body = self._read_json_body()
                overrides = {k: body[k] for k in RERUN_PARAM_KEYS if k in body}
                try:
                    self._send_json(self.studio_app.preview_rerun(job_id, overrides, from_stage=body.get("from_stage")))
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "rerun":
                # Re-run with new parameters. Unlike delete this is recoverable —
                # the stages it invalidates are rebuilt from the cached Source /
                # Transcribe / Segment artifacts — so it carries no `confirm`
                # gate, but it does overwrite the rendered output and spend API
                # quota, which is why the response reports exactly what it
                # invalidated and what it reused.
                job_id = parts[2]
                body = self._read_json_body()
                overrides = {k: body[k] for k in RERUN_PARAM_KEYS if k in body}
                try:
                    result = self.studio_app.rerun_job(job_id, overrides, from_stage=body.get("from_stage"))
                    self._send_json(result, status=HTTPStatus.ACCEPTED)
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except Exception as exc:
                    logger.exception("Failed to re-run job %s: %s", job_id, exc)
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if len(parts) == 4 and parts[3] == "delete":
                # The legacy POST alias for the same irreversible operation.
                # Gated identically: otherwise the confirmation requirement
                # would be bypassable with a one-word method change.
                job_id = parts[2]
                # parsed.query (the raw string), not the parse_qs dict above:
                # the confirmation is read with `unquote`, never plus-folded.
                if not self._require_delete_confirmation(job_id, parsed.query):
                    return
                try:
                    deleted_info = self.studio_app.delete_job(job_id)
                    self._send_json({"deleted": True, "job_id": job_id, "details": deleted_info})
                except FileNotFoundError:
                    self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    logger.exception("Error deleting job %s: %s", job_id, exc)
                    self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if (
                len(parts) == 6 and parts[3] == "segments" and parts[5] == "override"
            ):  # /api/jobs/<job_id>/segments/<seg_id>/override
                job_id = parts[2]
                segment_id = parts[4]
                body = self._read_json_body()
                reason = body.get("reason", "Manually approved in Studio")
                try:
                    record = self.studio_app.override_alignment(job_id, segment_id, reason=reason)
                    self._send_json({"ok": True, "override": record})
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

            if (
                len(parts) == 6 and parts[3] == "segments" and parts[5] == "regenerate"
            ):  # /api/jobs/<job_id>/segments/<seg_id>/regenerate
                job_id = parts[2]
                segment_id = parts[4]
                try:
                    result = self.studio_app.regenerate_segment(job_id, segment_id)
                    self._send_json(result)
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
                    impact = self.studio_app.get_segment_chunk_impact(job_id, segment_id)
                    self._send_json(
                        {
                            "updated": ok,
                            "job_id": job_id,
                            "segment_id": segment_id,
                            "impact": impact,
                        }
                    )
                except Exception as exc:
                    self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
                return

        if path == "/api/config":
            try:
                body = self._read_json_body()
                updates = body.get("settings")
                if not isinstance(updates, dict) or not updates:
                    self._send_error_json("Missing 'settings' object in request body")
                    return
                result = self.studio_app.update_settings(updates)
                self._send_json({"status": "saved", **result})
            except ConfigurationError as exc:
                self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                logger.exception("Failed to save settings: %s", exc)
                self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/config/api-key":
            try:
                body = self._read_json_body()
                if not isinstance(body, dict):
                    self._send_error_json("Request body must be a JSON object", HTTPStatus.BAD_REQUEST)
                    return
                unexpected = sorted(set(body.keys()) - {"api_key"})
                if unexpected:
                    self._send_error_json(
                        f"Unsupported field(s): {', '.join(unexpected)}",
                        HTTPStatus.BAD_REQUEST,
                        code="invalid_request",
                    )
                    return
                raw_key = body.get("api_key")
                if not isinstance(raw_key, str):
                    self._send_error_json(
                        "Missing 'api_key' string in request body",
                        HTTPStatus.BAD_REQUEST,
                        code="invalid_request",
                    )
                    return
                result = self.studio_app.set_google_api_key(raw_key)
                self._send_json({"status": "saved", **result})
            except ConfigurationError as exc:
                self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST, code="configuration_error")
            except Exception:
                # Deliberately do not log request body or raw exception text that might contain key material.
                logger.error("Failed to save Google API key")
                self._send_error_json("Could not save Google API key", HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/shutdown":
            if not self.allow_http_shutdown:
                self._send_error_json(
                    "HTTP shutdown is disabled in Desktop mode. Close the Luvio Desktop window to shut down safely.",
                    status=HTTPStatus.FORBIDDEN,
                    code="desktop_shutdown_disabled",
                )
                return

            # Security: enforce localhost only
            client_ip = self.client_address[0]
            if client_ip not in ("127.0.0.1", "::1", "localhost"):
                self._send_error_json("Forbidden", HTTPStatus.FORBIDDEN)
                return

            self._send_json({"status": "shutting_down"})
            import time

            def _stop() -> None:
                time.sleep(0.1)
                self.server.shutdown()

            threading.Thread(target=_stop, daemon=True).start()
            return

        self._send_error_json("Endpoint not found", HTTPStatus.NOT_FOUND)

    def _handle_upload(self, query: dict[str, list[str]]) -> None:
        """Accept a raw binary video upload (browser file picker).

        Always sends a JSON response unless the client already went away, so
        the browser never sees a bare connection drop as "Network error".
        """
        try:
            self._do_handle_upload(query)
        except (BrokenPipeError, ConnectionResetError):
            logger.warning("Upload client went away before response could be sent")
        except Exception as exc:
            logger.exception("Upload failed: %s", exc)
            try:
                self._send_error_json(f"Upload failed: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR)
            except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                pass

    def _do_handle_upload(self, query: dict[str, list[str]]) -> None:
        """Accept a raw binary video upload (browser file picker).

        The browser cannot share a real filesystem path with the server, so the
        Studio UI uploads the picked file here. Expects the raw file bytes as
        the request body with ``?filename=<original name>``. Streams to disk in
        chunks to support large videos without buffering in memory.
        """
        raw_name = (query.get("filename") or [""])[0]
        if not raw_name:
            # Fall back to Content-Disposition: attachment; filename="..."
            disposition = self.headers.get("Content-Disposition", "")
            match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition)
            if match:
                raw_name = urllib.parse.unquote(match.group(1).strip())
        filename = sanitize_upload_filename(raw_name or "upload.mp4")

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            content_length = 0
        if content_length <= 0:
            self._send_error_json("Missing or empty upload body (Content-Length required)")
            return
        if content_length > UPLOAD_MAX_BYTES:
            self._send_error_json(
                f"Upload too large ({content_length} bytes, limit {UPLOAD_MAX_BYTES})",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return

        logger.info("Upload started: %s (%d bytes)", filename, content_length)

        try:
            upload_dir = Path(self.studio_app.base_dir) / UPLOAD_DIR_NAME
            upload_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.exception("Could not create upload dir: %s", exc)
            self._send_error_json(
                f"Could not prepare upload directory: {exc}",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return

        dest = unique_upload_path(upload_dir, filename)
        remaining = content_length
        try:
            with open(dest, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            logger.warning("Upload connection aborted for %s: %s", filename, exc)
            try:
                if dest.exists():
                    dest.unlink()
            except OSError:
                pass
            return

        if remaining != 0:
            try:
                if dest.exists():
                    dest.unlink()
            except OSError:
                pass
            self._send_error_json("Incomplete upload body (connection truncated)")
            return

        try:
            size = dest.stat().st_size
        except OSError as exc:
            self._send_error_json(f"Upload saved but unreadable: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        logger.info("Upload saved: %s (%d bytes)", dest, size)
        self._send_json({"path": str(dest.resolve()), "filename": dest.name, "size": size})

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

    def _handle_sse(self, job_id: str) -> None:
        """Handle Server-Sent Events with initial verified snapshot then live stream."""
        try:
            status = self.studio_app.get_status(job_id)
        except FileNotFoundError:
            self._send_error_json(f"Job {job_id} not found", HTTPStatus.NOT_FOUND)
            return
        except ValueError as exc:
            self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:
            self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        # 1. Subscribe to live stream FIRST to eliminate race condition
        q = self.studio_app.subscribe_events(job_id)

        # 2. Snapshot (defensively validated on-disk state)
        snapshot_payload = json.dumps({"event": "snapshot", "job_id": job_id, "data": status}, ensure_ascii=False)
        try:
            self.wfile.write(f"event: snapshot\ndata: {snapshot_payload}\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.studio_app.unsubscribe_events(job_id, q)
            return

        try:
            last_ping = time.monotonic()
            while True:
                if self.sse_stop is not None and self.sse_stop.is_set():
                    self.close_connection = True
                    break
                try:
                    event_data = q.get(timeout=0.25)
                    evt_type = event_data.get("event", "stage_completed")
                    payload = json.dumps(event_data, ensure_ascii=False)
                    self.wfile.write(f"event: {evt_type}\ndata: {payload}\n\n".encode())
                    self.wfile.flush()
                    last_ping = time.monotonic()
                except queue.Empty:
                    if time.monotonic() - last_ping >= 10.0:
                        # Keep-alive comment ping
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug("SSE client disconnected for job %s", job_id)
        finally:
            self.studio_app.unsubscribe_events(job_id, q)

    def _serve_media(self, job_id: str, artifact_key: str) -> None:
        """Serve audio/video media with HTTP Range request support (RFC 7233 206 Partial Content)."""
        try:
            target = self.studio_app.resolve_media_artifact(job_id, artifact_key)
        except PermissionError as exc:
            self._send_error_json(str(exc), HTTPStatus.FORBIDDEN)
            return
        except FileNotFoundError as exc:
            self._send_error_json(str(exc), HTTPStatus.NOT_FOUND)
            return
        except ValueError as exc:
            self._send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:
            logger.exception("Media resolution failed: %s", exc)
            self._send_error_json(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        file_size = target.stat().st_size
        mime, _ = mimetypes.guess_type(str(target))
        mime = mime or "application/octet-stream"

        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            # Parse Range: bytes=start-end
            raw_range = range_header[len("bytes=") :].strip()
            parts = raw_range.split("-", 1)
            try:
                if parts[0] == "":
                    # Suffix byte range: bytes=-N
                    suffix = int(parts[1])
                    start = max(0, file_size - suffix)
                    end = file_size - 1
                elif parts[1] == "":
                    # Prefix range: bytes=N-
                    start = int(parts[0])
                    end = file_size - 1
                else:
                    # Standard range: bytes=N-M
                    start = int(parts[0])
                    end = min(int(parts[1]), file_size - 1)
            except ValueError:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            if start >= file_size or start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            content_length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(content_length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            CHUNK_SIZE = 64 * 1024
            try:
                with open(target, "rb") as f:
                    f.seek(start)
                    bytes_left = content_length
                    while bytes_left > 0:
                        read_len = min(CHUNK_SIZE, bytes_left)
                        chunk = f.read(read_len)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        bytes_left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        else:
            # Full content (200 OK)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            CHUNK_SIZE = 64 * 1024
            try:
                with open(target, "rb") as f:
                    while True:
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass


def create_server(
    app: StudioApplication,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    shutdown_gate: ShutdownGate | None = None,
    sse_stop: threading.Event | None = None,
    allow_http_shutdown: bool = True,
) -> ThreadingHTTPServer:
    """Create the ThreadingHTTPServer wired to StudioApplication with address reuse enabled."""

    _gate = shutdown_gate
    _sse_stop = sse_stop
    _allow_http_shutdown = allow_http_shutdown

    class Handler(StudioRequestHandler):
        studio_app = app
        shutdown_gate = _gate
        sse_stop = _sse_stop
        allow_http_shutdown = _allow_http_shutdown

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True
        block_on_close = False

    server = ReusableThreadingHTTPServer((host, port), Handler)
    return server


def run_studio_server(
    port: int = 8765,
    base_dir: Path | str | None = None,
    open_browser: bool = True,
) -> None:
    """Run the Studio Web server with main-thread asyncio event loop."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    studio_app = StudioApplication(base_dir=base_dir, loop=loop)

    try:
        server = create_server(studio_app, host="127.0.0.1", port=port)
    except OSError as exc:
        studio_app.close()
        loop.close()
        if exc.errno == errno.EADDRINUSE:
            print(
                f"Error: Port {port} is already in use (http://127.0.0.1:{port}). "
                "Stop the existing server or pass --port <port>.",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        raise
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    url = f"http://127.0.0.1:{port}"
    print("\n=======================================================")
    print(f"  [Studio] Luvio Local Web Studio running at: {url}")
    print("  Press Ctrl+C to stop.")
    print("=======================================================\n")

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
        studio_app.close()
        server.shutdown()
        server.server_close()
        loop.close()
