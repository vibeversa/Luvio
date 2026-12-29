"""Luvio Desktop entry point (Option A: pywebview + in-process Studio backend).

Runs:
- Main / GUI thread: pywebview native window loading the existing Web Studio UI.
- Backend thread: asyncio event loop for StudioApplication jobs.
- HTTP server thread: existing ThreadingHTTPServer bound strictly to 127.0.0.1.

Launch with:
    python -m app.desktop [--job-dir <dir>] [--port <port>] [--debug]
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.errors import ConfigurationError
from app.studio.application import StudioApplication
from app.studio.server import ShutdownGate, create_server
from app.util.paths import get_default_job_dir
from app.util.process_manager import SubprocessManager

logger = logging.getLogger("app.desktop")

DEFAULT_HTTP_DRAIN_TIMEOUT = 5.0
DEFAULT_TASK_WAIT_TIMEOUT = 5.0
DEFAULT_SUBPROCESS_DRAIN_TIMEOUT = 5.0
DEFAULT_THREAD_JOIN_TIMEOUT = 3.0


def _is_usable_download_dir(candidate: str | Path | None) -> bool:
    """Return True if candidate is an existing, writable directory."""
    if not candidate:
        return False
    path = Path(candidate)
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def resolve_linux_download_dir(
    glib_dir: str | None,
    *,
    home_dir: Path | None = None,
    temp_dir: Path | None = None,
) -> str | None:
    """Return a valid download directory for Linux GTK, or None if none is usable.

    Preserves a valid GLib download directory when present; otherwise prefers
    an existing writable ``~/Downloads``, then the home directory, then the
    system temporary directory.
    """
    if _is_usable_download_dir(glib_dir):
        return str(glib_dir)

    home = home_dir if home_dir is not None else Path.home()
    tmp = temp_dir if temp_dir is not None else Path(tempfile.gettempdir())
    for candidate in (home / "Downloads", home, tmp):
        if _is_usable_download_dir(candidate):
            return str(candidate)
    return None


def install_linux_gtk_download_fallback(*, platform: str | None = None) -> bool:
    """Guard pywebview's GTK download dialog against GLib returning None.

    No-op on non-Linux platforms or when ``webview.platforms.gtk`` is not loaded.
    Returns True if the fallback wrapper is installed (or already active).
    """
    active_platform = sys.platform if platform is None else platform
    if active_platform != "linux":
        return False

    gtk_mod = sys.modules.get("webview.platforms.gtk")
    if gtk_mod is None:
        return False

    browser_view = getattr(gtk_mod, "BrowserView", None)
    glib_mod = getattr(gtk_mod, "glib", None)
    file_dialog = getattr(gtk_mod, "FileDialog", None)
    if browser_view is None or glib_mod is None or file_dialog is None:
        return False

    existing = getattr(browser_view, "on_download_decide_destination", None)
    if existing is None:
        return False
    if getattr(existing, "_luvio_download_fallback", False):
        return True

    def _safe_on_download_decide_destination(self: Any, download: Any, suggested_filename: str) -> None:
        glib_dir = glib_mod.get_user_special_dir(glib_mod.UserDirectory.DIRECTORY_DOWNLOAD)
        download_dir = resolve_linux_download_dir(glib_dir)
        if download_dir is None:
            logger.warning(
                "No usable download directory found for GTK save dialog; cancelling download %r",
                suggested_filename,
            )
            download.cancel()
            return

        destination = self.create_file_dialog(
            file_dialog.SAVE,
            download_dir,
            False,
            suggested_filename,
            (),
        )
        if destination:
            destination_uri = glib_mod.filename_to_uri(destination[0])
            download.set_destination(destination_uri)
        else:
            download.cancel()

    _safe_on_download_decide_destination._luvio_download_fallback = True  # type: ignore[attr-defined]
    browser_view.on_download_decide_destination = _safe_on_download_decide_destination
    logger.debug("Installed Linux GTK download directory fallback")
    return True


def _dispatch_winforms_dialog(
    window: Any,
    show_callback: Callable[[Any, Any], Any],
    *,
    dialog_kind: str,
    winforms_mod: Any | None = None,
    func_type: Any | None = None,
    type_type: Any | None = None,
) -> tuple[bool, Any]:
    """Run a WinForms dialog callback on the UI thread owned by ``window.native``.

    Validates form existence, disposal state, WinForms API availability, and
    cross-thread handle creation before invoking. Returns ``(ok, result)``;
    never raises.
    """
    try:
        form = getattr(window, "native", None)
        if form is None:
            logger.error("Windows native form unavailable for %s dialog", dialog_kind)
            return False, None

        if bool(getattr(form, "IsDisposed", False)) or bool(getattr(form, "Disposing", False)):
            logger.warning("Windows native form is disposed or disposing; failing %s dialog closed", dialog_kind)
            return False, None

        if winforms_mod is None or func_type is None or type_type is None:
            wf_platform = sys.modules.get("webview.platforms.winforms")
            if wf_platform is None:
                logger.error("webview.platforms.winforms not loaded for %s dialog", dialog_kind)
                return False, None
            if winforms_mod is None:
                winforms_mod = getattr(wf_platform, "WinForms", None)
            if func_type is None:
                func_type = getattr(wf_platform, "Func", None)
            if type_type is None:
                type_type = getattr(wf_platform, "Type", None)

        if winforms_mod is None or func_type is None or type_type is None:
            logger.error("WinForms dialog APIs unavailable for %s dialog", dialog_kind)
            return False, None

        invoke_required = bool(getattr(form, "InvokeRequired", False))
        if invoke_required and not bool(getattr(form, "IsHandleCreated", True)):
            logger.warning(
                "Windows native form handle not created for cross-thread Invoke; failing %s dialog closed",
                dialog_kind,
            )
            return False, None

        result_holder: list[Any] = [None]

        def _show() -> None:
            result_holder[0] = show_callback(form, winforms_mod)

        if invoke_required:
            form.Invoke(func_type[type_type](_show))
        else:
            _show()
        return True, result_holder[0]
    except Exception as exc:
        logger.exception("Windows %s dialog failed: %s", dialog_kind, exc)
        return False, None


def show_confirmation_dialog(
    window: Any,
    title: str,
    message: str,
    *,
    platform: str | None = None,
    winforms_mod: Any | None = None,
    func_type: Any | None = None,
    type_type: Any | None = None,
) -> bool:
    """Display a modal OK/Cancel confirmation dialog using platform-safe GUI dispatch.

    - On Windows, calls ``WinForms.MessageBox.Show(form, ...)`` marshaled onto
      the UI thread via ``form.Invoke(Func[Type](...))`` when ``InvokeRequired``
      is True so the dialog is explicitly owned by the Luvio native window and
      never invoked unowned from the shutdown worker thread.
    - On Linux (GTK) and macOS (Cocoa), delegates to
      ``window.create_confirmation_dialog()``, which pywebview marshals to the
      main loop via ``glib.idle_add`` / ``AppHelper.callAfter`` when called from
      the shutdown worker thread.
    - Note: pywebview 6.2.1's Cocoa backend discards ``title`` in
      ``create_confirmation_dialog()``; left unchanged without monkey-patching.
    - Always fails closed (returns False) on any error.
    """
    active_platform = sys.platform if platform is None else platform
    if active_platform == "win32":
        ok, result = _dispatch_winforms_dialog(
            window,
            lambda form, wf: (
                wf.MessageBox.Show(
                    form,
                    message,
                    title,
                    wf.MessageBoxButtons.OKCancel,
                )
                == wf.DialogResult.OK
            ),
            dialog_kind="confirmation",
            winforms_mod=winforms_mod,
            func_type=func_type,
            type_type=type_type,
        )
        return ok and bool(result)

    try:
        return bool(window.create_confirmation_dialog(title, message))
    except Exception as exc:
        logger.exception("Confirmation dialog failed: %s", exc)
        return False


def show_info_dialog(
    window: Any,
    title: str,
    message: str,
    *,
    platform: str | None = None,
    winforms_mod: Any | None = None,
    func_type: Any | None = None,
    type_type: Any | None = None,
    gtk_mod: Any | None = None,
    glib_mod: Any | None = None,
    cocoa_appkit: Any | None = None,
    cocoa_apphelper: Any | None = None,
) -> bool:
    """Display a modal OK-only informational dialog using platform-safe GUI dispatch.

    - On Windows, calls ``WinForms.MessageBox.Show(form, ..., OK, Information)``
      owned by ``window.native`` and marshaled onto the UI thread when needed.
    - On Linux (GTK), dispatches an OK-only ``Gtk.MessageDialog`` (INFO) owned
      by the window onto the GTK main loop via ``glib.idle_add``.
    - On macOS (Cocoa), dispatches an OK-only ``AppKit.NSAlert`` onto the Cocoa
      main thread via ``AppHelper.callAfter`` without modifying pywebview internals.
    - Never raises; returns True if the dialog was shown, False otherwise.
    """
    active_platform = sys.platform if platform is None else platform
    if active_platform == "win32":
        ok, _ = _dispatch_winforms_dialog(
            window,
            lambda form, wf: wf.MessageBox.Show(
                form,
                message,
                title,
                wf.MessageBoxButtons.OK,
                wf.MessageBoxIcon.Information,
            ),
            dialog_kind="informational",
            winforms_mod=winforms_mod,
            func_type=func_type,
            type_type=type_type,
        )
        return ok

    if active_platform == "linux":
        try:
            gtk_platform = sys.modules.get("webview.platforms.gtk")
            gtk_api = gtk_mod if gtk_mod is not None else getattr(gtk_platform, "gtk", None)
            glib_api = glib_mod if glib_mod is not None else getattr(gtk_platform, "glib", None)
            if gtk_api is None or glib_api is None:
                logger.warning("GTK modules unavailable for informational dialog")
                return False

            parent = None
            browser_view_cls = getattr(gtk_platform, "BrowserView", None)
            instances = getattr(browser_view_cls, "instances", None)
            uid = getattr(window, "uid", None)
            if isinstance(instances, dict) and uid in instances:
                parent = getattr(instances[uid], "window", None)
            if parent is None:
                parent = getattr(window, "native", None)

            done = threading.Semaphore(0)
            shown = [False]

            def _show_gtk() -> bool:
                try:
                    dialog = gtk_api.MessageDialog(
                        parent=parent,
                        flags=gtk_api.DialogFlags.MODAL | gtk_api.DialogFlags.DESTROY_WITH_PARENT,
                        type=gtk_api.MessageType.INFO,
                        buttons=gtk_api.ButtonsType.OK,
                        text=title,
                        message_format=message,
                    )
                    try:
                        dialog.run()
                    finally:
                        dialog.destroy()
                    shown[0] = True
                except Exception as exc:
                    logger.exception("Linux GTK informational dialog failed: %s", exc)
                finally:
                    done.release()
                return False

            glib_api.idle_add(_show_gtk)
            done.acquire()
            return shown[0]
        except Exception as exc:
            logger.exception("Linux informational dialog failed: %s", exc)
            return False

    if active_platform == "darwin":
        try:
            appkit = cocoa_appkit if cocoa_appkit is not None else sys.modules.get("AppKit")
            apphelper = (
                cocoa_apphelper
                if cocoa_apphelper is not None
                else sys.modules.get("PyObjCTools.AppHelper")
            )
            if appkit is None or apphelper is None:
                logger.warning("Cocoa modules unavailable for informational dialog")
                return False

            done = threading.Semaphore(0)
            shown = [False]

            def _show_cocoa() -> None:
                try:
                    appkit.NSApplication.sharedApplication()
                    appkit.NSRunningApplication.currentApplication().activateWithOptions_(
                        appkit.NSApplicationActivateIgnoringOtherApps
                    )
                    alert = appkit.NSAlert.alloc().init()
                    alert.addButtonWithTitle_("OK")
                    alert.setMessageText_(title)
                    alert.setInformativeText_(message)
                    info_style = getattr(appkit, "NSAlertStyleInformational", None)
                    if info_style is None:
                        info_style = getattr(appkit, "NSInformationalAlertStyle", None)
                    if info_style is not None:
                        alert.setAlertStyle_(info_style)
                    alert.runModal()
                    shown[0] = True
                except Exception as exc:
                    logger.exception("macOS Cocoa informational dialog failed: %s", exc)
                finally:
                    done.release()

            apphelper.callAfter(_show_cocoa)
            done.acquire()
            return shown[0]
        except Exception as exc:
            logger.exception("macOS informational dialog failed: %s", exc)
            return False

    logger.warning("Unsupported platform %r for informational dialog", active_platform)
    return False


def wait_for_task(
    task: Any,
    loop: asyncio.AbstractEventLoop | None,
    timeout: float,
) -> bool:
    """Wait up to ``timeout`` seconds for a Future or asyncio.Task from a non-loop thread.

    Never calls ``task.result(timeout=...)`` on an ``asyncio.Task``.
    Returns True if the task finished before the timeout (even if cancelled or errored).
    """
    remaining = max(0.0, timeout)
    if isinstance(task, concurrent.futures.Future):
        try:
            task.result(timeout=remaining)
        except concurrent.futures.TimeoutError:
            return False
        except BaseException:
            # CancelledError or job exception still means the task has finished.
            return True
        return True

    if isinstance(task, asyncio.Task):
        if task.done():
            return True
        if loop is None or loop.is_closed():
            return False
        done_event = threading.Event()

        def _attach() -> None:
            if task.done():
                done_event.set()
            else:
                task.add_done_callback(lambda _fut: done_event.set())

        try:
            loop.call_soon_threadsafe(_attach)
        except RuntimeError:
            return task.done()
        return done_event.wait(timeout=remaining)

    # Unknown handle fallback: check done() if available.
    if hasattr(task, "done"):
        return bool(task.done())
    return True


class DesktopShutdownCoordinator:
    """Implements the deterministic Phase A–G Desktop shutdown state machine."""

    def __init__(
        self,
        *,
        studio_app: StudioApplication,
        server: Any,
        loop: asyncio.AbstractEventLoop,
        backend_thread: threading.Thread,
        shutdown_gate: ShutdownGate,
        sse_stop: threading.Event,
        subprocess_manager: type[SubprocessManager] = SubprocessManager,
        http_drain_timeout: float = DEFAULT_HTTP_DRAIN_TIMEOUT,
        task_wait_timeout: float = DEFAULT_TASK_WAIT_TIMEOUT,
        subprocess_drain_timeout: float = DEFAULT_SUBPROCESS_DRAIN_TIMEOUT,
        thread_join_timeout: float = DEFAULT_THREAD_JOIN_TIMEOUT,
        confirm_active_jobs: Callable[[list[str]], bool] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.studio_app = studio_app
        self.server = server
        self.loop = loop
        self.backend_thread = backend_thread
        self.shutdown_gate = shutdown_gate
        self.sse_stop = sse_stop
        self.subprocess_manager = subprocess_manager
        self.http_drain_timeout = http_drain_timeout
        self.task_wait_timeout = task_wait_timeout
        self.subprocess_drain_timeout = subprocess_drain_timeout
        self.thread_join_timeout = thread_join_timeout
        self.confirm_active_jobs = confirm_active_jobs
        self.on_notice = on_notice

        self._attempt_lock = threading.Lock()
        self._in_progress = False
        self._worker_thread: threading.Thread | None = None
        self.shutdown_blocked = False
        self.shutdown_completed = False
        self.last_status: str = "idle"
        self.unfinished_jobs: list[str] = []

    def _snapshot_active_jobs(self) -> list[tuple[str, Any]]:
        active: list[tuple[str, Any]] = []
        for job_id, task in list(self.studio_app._active_tasks.items()):
            try:
                is_done = bool(task.done()) if hasattr(task, "done") else True
            except Exception:
                is_done = False
            if not is_done:
                active.append((job_id, task))
        return active

    def _notify(self, message: str) -> None:
        logger.warning("%s", message)
        if self.on_notice is not None:
            try:
                self.on_notice(message)
            except Exception:
                pass

    def request_shutdown(self) -> bool:
        """Execute shutdown synchronously. Returns True iff the window may safely close."""
        with self._attempt_lock:
            if self.shutdown_completed:
                return True
            if self._in_progress:
                self.last_status = "shutdown_in_progress"
                return False
            self._in_progress = True

        try:
            return self._run_shutdown_phases()
        finally:
            with self._attempt_lock:
                self._in_progress = False

    def start_async_shutdown(
        self,
        on_complete: Callable[[bool], None] | None = None,
    ) -> bool:
        """Reserve shutdown and launch a single non-blocking worker thread.

        Returns True if a new worker was started, or False if shutdown is already
        complete or already in progress. Never holds ``_attempt_lock`` across
        blocking operations, dialogs, joins, or I/O.
        """
        with self._attempt_lock:
            if self.shutdown_completed or self._in_progress:
                if self._in_progress:
                    self.last_status = "shutdown_in_progress"
                return False
            self._in_progress = True

        def _worker() -> None:
            completed = False
            try:
                completed = self._run_shutdown_phases()
            except Exception as exc:
                logger.exception("Unhandled exception in Desktop shutdown worker: %s", exc)
                self.last_status = "shutdown_error"
                self._notify(
                    f"Shutdown encountered an unexpected error: {exc}. "
                    "Please try closing the window again."
                )
            finally:
                with self._attempt_lock:
                    if self._worker_thread is worker:
                        self._in_progress = False
                        self._worker_thread = None
            if on_complete is not None:
                try:
                    on_complete(completed)
                except Exception as exc:
                    logger.exception("Shutdown on_complete callback raised: %s", exc)

        worker = threading.Thread(target=_worker, name="luvio-shutdown", daemon=True)
        with self._attempt_lock:
            self._worker_thread = worker
        try:
            worker.start()
        except Exception as exc:
            with self._attempt_lock:
                if self._worker_thread is worker:
                    self._worker_thread = None
                    self._in_progress = False
                    if not self.shutdown_completed:
                        self.last_status = "worker_start_failed"
            logger.exception("Failed to start Desktop shutdown worker thread: %s", exc)
            return False
        return True

    def _run_shutdown_phases(self) -> bool:
        # If a previous attempt reached Phase E and timed out, subprocess admission
        # is permanently closed. Only retry from Phase E onward; never reopen.
        if self.shutdown_blocked:
            return self._finish_from_phase_e()

        # Phase A — Close HTTP admission and drain in-flight gated operations BEFORE
        # taking the authoritative active-job snapshot or asking for confirmation.
        # This closes the race where a job starts while the dialog is open.
        server_shutdown_started = False
        self.sse_stop.set()
        self.shutdown_gate.close()
        try:
            if not self.shutdown_gate.wait_drained(timeout=self.http_drain_timeout):
                # Abort completely: zero destructive shutdown action has occurred.
                self.sse_stop.clear()
                self.shutdown_gate.reopen()
                self.last_status = "http_drain_timeout"
                self._notify(
                    "An upload or active request is still finishing. "
                    "Please wait a moment and try closing the window again."
                )
                return False

            # Phase B — Authoritative active-job snapshot & fail-closed confirmation
            authoritative_active = self._snapshot_active_jobs()
            if authoritative_active and self.confirm_active_jobs is not None:
                job_ids = [jid for jid, _ in authoritative_active]
                try:
                    approved = bool(self.confirm_active_jobs(job_ids))
                except Exception as exc:
                    logger.exception("Confirmation dialog raised during shutdown: %s", exc)
                    self.sse_stop.clear()
                    self.shutdown_gate.reopen()
                    self.last_status = "confirmation_failed"
                    return False
                if not approved:
                    self.sse_stop.clear()
                    self.shutdown_gate.reopen()
                    self.last_status = "cancelled_by_user"
                    return False

            # Phase C — Stop HTTP intake & confirm final active-job snapshot
            server_shutdown_started = True
            try:
                self.server.shutdown()
            except Exception as exc:
                logger.warning("HTTP server shutdown raised: %s", exc)
            final_active = self._snapshot_active_jobs()
        except Exception:
            if not server_shutdown_started and not self.shutdown_blocked:
                self.sse_stop.clear()
                self.shutdown_gate.reopen()
            raise

        # Phase D — Pause active jobs and await captured task completion while loop is live
        for job_id, _ in final_active:
            try:
                self.studio_app.pause_job(job_id)
            except Exception as exc:
                logger.warning("Failed to pause job %s during shutdown: %s", job_id, exc)

        deadline = time.monotonic() + max(0.0, self.task_wait_timeout)
        self.unfinished_jobs = []
        for job_id, task in final_active:
            remaining = max(0.0, deadline - time.monotonic())
            if not wait_for_task(task, self.loop, timeout=remaining):
                self.unfinished_jobs.append(job_id)
                logger.warning("Job %s did not finish cleanup within shutdown timeout", job_id)

        # Phases E–G
        return self._finish_from_phase_e()

    def _finish_from_phase_e(self) -> bool:
        # Phase E — Close subprocess creation and wait for in-progress Popen() calls
        drained = self.subprocess_manager.begin_shutdown(timeout=self.subprocess_drain_timeout)
        if not drained:
            self.shutdown_blocked = True
            self.last_status = "subprocess_drain_timeout"
            self._notify(
                "A background process is still starting. Shutdown is paused to avoid "
                "leaving an untracked process; please try closing again shortly."
            )
            return False

        self.shutdown_blocked = False

        # Phase F — Global process cleanup (only after successful begin_shutdown)
        try:
            terminated = self.subprocess_manager.terminate_all()
            logger.info("Desktop shutdown terminated %d remaining subprocess(es)", terminated)
        except Exception as exc:
            logger.warning("Global subprocess termination raised: %s", exc)

        # Phase G — Final resource cleanup
        try:
            if not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.loop.stop)
        except RuntimeError:
            pass

        thread_exited = True
        if self.backend_thread.is_alive():
            self.backend_thread.join(timeout=self.thread_join_timeout)
            thread_exited = not self.backend_thread.is_alive()

        if not thread_exited:
            self.last_status = "backend_thread_timeout"
            self._notify("Backend event-loop thread did not stop before timeout; skipping loop.close().")

        try:
            self.studio_app.close()
        except Exception as exc:
            logger.warning("StudioApplication.close() raised: %s", exc)

        try:
            self.server.server_close()
        except Exception as exc:
            logger.warning("HTTP server_close() raised: %s", exc)

        if thread_exited and not self.loop.is_closed():
            try:
                self.loop.close()
            except Exception as exc:
                logger.warning("Event loop close() raised: %s", exc)

        if thread_exited and not self.unfinished_jobs:
            self.last_status = "clean"
        elif thread_exited:
            self.last_status = "completed_with_unfinished_jobs"
        self.shutdown_completed = True
        return True


def _start_backend_loop() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)

        def _handle_loop_exception(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            msg = context.get("message", "Unhandled asyncio exception")
            logger.error("Backend event loop exception: %s (%s)", msg, exc)

        loop.set_exception_handler(_handle_loop_exception)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, name="luvio-backend-loop", daemon=True)
    thread.start()
    if not ready.wait(timeout=10.0):
        raise RuntimeError("Backend asyncio event loop failed to start within 10s")
    return loop, thread


def _show_startup_error(title: str, message: str) -> None:
    """Display a concise native startup error dialog when GUI launch cannot continue."""
    logger.error("%s: %s", title, message)
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, title, 0x00000010)  # MB_ICONERROR
            return
        except Exception:
            pass
    if sys.stderr is not None:
        sys.stderr.write(f"{title}: {message}\n")
        sys.stderr.flush()


def run_desktop(
    *,
    base_dir: Path | str | None = None,
    port: int = 0,
    debug: bool = False,
) -> int:
    """Launch Luvio Desktop using pywebview (Option A: same Python process)."""
    try:
        import webview
    except ImportError:
        print(
            "Error: pywebview is not installed. Install the desktop extra with:\n  pip install -e '.[desktop]'",
            file=sys.stderr,
        )
        return 1

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    loop, backend_thread = _start_backend_loop()
    effective_base_dir = base_dir if base_dir is not None else get_default_job_dir()
    try:
        studio_app = StudioApplication(base_dir=effective_base_dir, loop=loop, require_api_key=False)
    except ConfigurationError as exc:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        if backend_thread.is_alive():
            backend_thread.join(timeout=DEFAULT_THREAD_JOIN_TIMEOUT)
        if not backend_thread.is_alive() and not loop.is_closed():
            try:
                loop.close()
            except Exception:
                pass
        _show_startup_error(
            "Luvio Configuration Error",
            f"Luvio could not start due to invalid configuration:\n\n{exc}",
        )
        return 1
    shutdown_gate = ShutdownGate()
    sse_stop = threading.Event()
    server: Any | None = None
    http_thread: threading.Thread | None = None
    cleaned_up = False

    def _cleanup_before_gui() -> None:
        nonlocal cleaned_up
        if cleaned_up:
            return
        cleaned_up = True

        sse_stop.set()
        shutdown_gate.close()
        if server is not None:
            if http_thread is not None and http_thread.is_alive():
                try:
                    server.shutdown()
                except Exception as exc:
                    logger.warning("HTTP server shutdown during startup cleanup raised: %s", exc)
                http_thread.join(timeout=DEFAULT_THREAD_JOIN_TIMEOUT)
            try:
                server.server_close()
            except Exception as exc:
                logger.warning("HTTP server_close during startup cleanup raised: %s", exc)
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        if backend_thread.is_alive():
            backend_thread.join(timeout=DEFAULT_THREAD_JOIN_TIMEOUT)
        try:
            studio_app.close()
        except Exception as exc:
            logger.warning("StudioApplication.close during startup cleanup raised: %s", exc)
        if not backend_thread.is_alive() and not loop.is_closed():
            try:
                loop.close()
            except Exception as exc:
                logger.warning("Event loop close during startup cleanup raised: %s", exc)

    try:
        try:
            server = create_server(
                studio_app,
                host="127.0.0.1",
                port=port,
                shutdown_gate=shutdown_gate,
                sse_stop=sse_stop,
                allow_http_shutdown=False,
            )
        except OSError:
            if port != 0:
                logger.warning("Preferred port %d unavailable; falling back to dynamic localhost port", port)
                server = create_server(
                    studio_app,
                    host="127.0.0.1",
                    port=0,
                    shutdown_gate=shutdown_gate,
                    sse_stop=sse_stop,
                    allow_http_shutdown=False,
                )
            else:
                raise
    except Exception:
        _cleanup_before_gui()
        raise

    bound_host_raw, bound_port = server.server_address[0], server.server_address[1]
    bound_host = bound_host_raw.decode("utf-8") if isinstance(bound_host_raw, bytes) else str(bound_host_raw)
    server_ready = threading.Event()

    def _serve() -> None:
        server_ready.set()
        server.serve_forever()

    try:
        http_thread = threading.Thread(target=_serve, name="luvio-http-server", daemon=True)
        http_thread.start()
        if not server_ready.wait(timeout=10.0):
            raise RuntimeError("HTTP server thread failed to start within 10s")
    except Exception:
        _cleanup_before_gui()
        raise

    url = f"http://{bound_host}:{bound_port}/static/index.html"
    logger.info("Luvio Desktop backend listening at %s", url)

    # Enable Web Studio <a download> links to trigger native save dialogs.
    webview.settings["ALLOW_DOWNLOADS"] = True

    try:
        window = webview.create_window("Luvio · Dubbing Studio", url, width=1280, height=820, min_size=(960, 640))
    except Exception:
        _cleanup_before_gui()
        raise
    if window is None:
        logger.error("pywebview.create_window() returned None; aborting Desktop startup.")
        _cleanup_before_gui()
        return 1

    def _confirm(job_ids: list[str]) -> bool:
        count = len(job_ids)
        names = ", ".join(job_ids[:3]) + ("..." if count > 3 else "")
        msg = (
            f"{count} dubbing job(s) currently running ({names}).\n\n"
            "Pause running job(s) and exit Luvio? Completed stages remain resumable."
        )
        return show_confirmation_dialog(window, "Jobs In Progress", msg)

    def _notice(message: str) -> None:
        show_info_dialog(window, "Luvio Shutdown Notice", message)

    coordinator = DesktopShutdownCoordinator(
        studio_app=studio_app,
        server=server,
        loop=loop,
        backend_thread=backend_thread,
        shutdown_gate=shutdown_gate,
        sse_stop=sse_stop,
        confirm_active_jobs=_confirm,
        on_notice=_notice,
    )

    def _on_before_show() -> None:
        install_linux_gtk_download_fallback()

    def _on_complete(completed: bool) -> None:
        if completed:
            try:
                window.destroy()
            except Exception as exc:
                logger.warning("window.destroy() after shutdown raised: %s", exc)

    def _on_closing() -> bool:
        if coordinator.shutdown_completed:
            return True
        coordinator.start_async_shutdown(on_complete=_on_complete)
        return False

    window.events.before_show += _on_before_show
    window.events.closing += _on_closing
    webview.start(debug=debug)
    return 0


def run_smoke_test(*, report_path: Path | None = None) -> int:
    """Run a headless backend + static asset + FFmpeg smoke test and exit.

    Used by CI packaging jobs to verify frozen executables can initialize the
    backend loop, start the local HTTP server, serve static assets and
    ``/api/jobs``, locate bundled FFmpeg/FFprobe binaries, and shut down
    cleanly without opening a GUI window.
    """
    import json
    import urllib.request

    from app.ffmpeg import find_ffmpeg, find_ffprobe
    from app.studio.server import STATIC_DIR

    result: dict[str, Any] = {
        "ok": False,
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "static_dir": str(STATIC_DIR),
        "checks": {},
        "errors": [],
    }

    required_static = ("index.html", "guide.html", "studio.js", "studio.css")
    for rel in required_static:
        exists = (STATIC_DIR / rel).is_file()
        result["checks"][f"static_file:{rel}"] = exists
        if not exists:
            result["errors"].append(f"Missing static file: {STATIC_DIR / rel}")

    for tool, finder in (("ffmpeg", find_ffmpeg), ("ffprobe", find_ffprobe)):
        try:
            located = finder()
            result["checks"][tool] = str(located)
        except Exception as exc:
            result["checks"][tool] = None
            result["errors"].append(f"{tool} discovery failed: {exc}")

    with tempfile.TemporaryDirectory(prefix="luvio-smoke-") as tmp_dir:
        loop, backend_thread = _start_backend_loop()
        studio_app = StudioApplication(base_dir=Path(tmp_dir), loop=loop, require_api_key=False)
        shutdown_gate = ShutdownGate()
        sse_stop = threading.Event()
        server = create_server(
            studio_app,
            host="127.0.0.1",
            port=0,
            shutdown_gate=shutdown_gate,
            sse_stop=sse_stop,
            allow_http_shutdown=False,
        )
        bound_host_raw, bound_port = server.server_address[0], server.server_address[1]
        bound_host = bound_host_raw.decode("utf-8") if isinstance(bound_host_raw, bytes) else str(bound_host_raw)
        server_ready = threading.Event()

        def _serve() -> None:
            server_ready.set()
            server.serve_forever()

        http_thread = threading.Thread(target=_serve, name="luvio-smoke-http", daemon=True)
        http_thread.start()
        try:
            if not server_ready.wait(timeout=10.0):
                raise RuntimeError("HTTP server thread failed to start within 10s")
            base_url = f"http://{bound_host}:{bound_port}"
            for route in (
                "/static/index.html",
                "/static/guide.html",
                "/static/studio.js",
                "/static/studio.css",
                "/api/jobs",
                "/api/config/api-key",
            ):
                with urllib.request.urlopen(f"{base_url}{route}", timeout=5.0) as resp:
                    status = resp.status
                    body_len = len(resp.read())
                result["checks"][f"http:{route}"] = {"status": status, "bytes": body_len}
                if status != 200 or body_len == 0:
                    result["errors"].append(f"Unexpected response for {route}: status={status}, bytes={body_len}")
        except Exception as exc:
            result["errors"].append(f"HTTP smoke check failed: {exc}")
        finally:
            coordinator = DesktopShutdownCoordinator(
                studio_app=studio_app,
                server=server,
                loop=loop,
                backend_thread=backend_thread,
                shutdown_gate=shutdown_gate,
                sse_stop=sse_stop,
            )
            shutdown_ok = coordinator.request_shutdown()
            result["checks"]["shutdown_completed"] = shutdown_ok
            result["checks"]["shutdown_status"] = coordinator.last_status
            if not shutdown_ok:
                result["errors"].append(f"Shutdown did not complete: {coordinator.last_status}")
            if http_thread.is_alive():
                http_thread.join(timeout=DEFAULT_THREAD_JOIN_TIMEOUT)

    result["ok"] = len(result["errors"]) == 0
    payload = json.dumps(result, indent=2)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(payload + "\n", encoding="utf-8")
    if sys.stdout is not None:
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()
    return 0 if result["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Luvio Desktop (pywebview)")
    parser.add_argument("--job-dir", type=Path, default=None, help="Base job directory (default: .dub or user data dir when frozen)")
    parser.add_argument("--port", "-p", type=int, default=0, help="Preferred localhost port (default: 0, dynamic)")
    parser.add_argument("--debug", action="store_true", help="Enable WebView developer tools")
    parser.add_argument("--smoke-test", action="store_true", help="Run headless packaging smoke test and exit")
    parser.add_argument("--smoke-report", type=Path, default=None, help="Write --smoke-test JSON report to this path")
    args = parser.parse_args()
    if args.smoke_test:
        return run_smoke_test(report_path=args.smoke_report)
    return run_desktop(base_dir=args.job_dir, port=args.port, debug=args.debug)


if __name__ == "__main__":
    raise SystemExit(main())
