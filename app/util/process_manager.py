"""Subprocess lifecycle tracker and cooperative cancellation token.

Ensures that background dubbing operations and child processes (FFmpeg, Demucs)
can be cleanly cancelled without leaving orphaned processes.
"""

from __future__ import annotations

import collections
import contextvars
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any

logger = logging.getLogger("app.util.process_manager")

current_job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_job_id", default=None)
current_cancel_token: contextvars.ContextVar[CancellationToken | None] = contextvars.ContextVar(
    "current_cancel_token", default=None
)


class JobCancelledError(RuntimeError):
    """Raised when an operation is aborted due to job cancellation."""


class JobPausedError(RuntimeError):
    """Raised when an operation is aborted due to job being paused."""


class CancellationToken:
    """Thread-safe cooperative cancellation and pause token."""

    def __init__(self) -> None:
        self._cancelled = threading.Event()
        self._paused = threading.Event()

    def cancel(self) -> None:
        """Signal cancellation."""
        self._cancelled.set()

    def is_cancelled(self) -> bool:
        """Check if cancellation has been requested."""
        return self._cancelled.is_set()

    def pause(self) -> None:
        """Signal pause."""
        self._paused.set()

    def is_paused(self) -> bool:
        """Check if pause has been requested."""
        return self._paused.is_set()

    def check_cancelled(self) -> None:
        """Raise JobPausedError if paused, or JobCancelledError if cancelled."""
        if self._paused.is_set():
            raise JobPausedError("Job execution was paused by user")
        if self._cancelled.is_set():
            raise JobCancelledError("Job execution was cancelled by user")


DEFAULT_SUBPROCESS_TIMEOUT: float = 3600.0  # 1 hour default safety net


class SubprocessManager:
    """Thread-safe registry of running subprocess.Popen instances by job_id."""

    _active_procs: dict[str, set[subprocess.Popen[Any]]] = collections.defaultdict(set)
    _lock = threading.Lock()

    @classmethod
    def register_process(cls, job_id: str, proc: subprocess.Popen[Any]) -> None:
        """Register a running Popen handle under a job_id."""
        with cls._lock:
            cls._active_procs[job_id].add(proc)

    @classmethod
    def unregister_process(cls, job_id: str, proc: subprocess.Popen[Any]) -> None:
        """Unregister a completed Popen handle."""
        with cls._lock:
            procs = cls._active_procs.get(job_id)
            if procs:
                procs.discard(proc)
                if not procs:
                    cls._active_procs.pop(job_id, None)

    @classmethod
    def get_processes(cls, job_id: str) -> list[subprocess.Popen[Any]]:
        """Get list of active Popen instances for a job_id."""
        with cls._lock:
            return list(cls._active_procs.get(job_id, set()))

    @classmethod
    def terminate_job(cls, job_id: str) -> int:
        """Terminate all child processes for a job_id.

        On Windows, invokes taskkill /F /T to terminate child process trees cleanly.
        Returns the count of processes targeted.
        """
        procs = cls.get_processes(job_id)
        if not procs:
            return 0

        logger.info("Terminating %d subprocess(es) for job %s", len(procs), job_id)
        count = 0
        for proc in procs:
            try:
                if proc.poll() is None:  # Process is still running
                    count += 1
                    if sys.platform == "win32":
                        # Terminate entire process tree on Windows
                        try:
                            subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                capture_output=True,
                                check=False,
                            )
                        except Exception:
                            proc.kill()
                    else:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
            except Exception as exc:
                logger.warning("Error terminating process %s for job %s: %s", getattr(proc, "pid", None), job_id, exc)

        with cls._lock:
            cls._active_procs.pop(job_id, None)
        return count

    @classmethod
    def run_tracked(
        cls,
        cmd: list[str],
        job_id: str | None = None,
        cancel_token: CancellationToken | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[Any]:
        """Execute a command while registering its Popen handle with SubprocessManager.

        Periodically checks cancel_token and terminates process if cancelled.
        Applies a configurable timeout (default 3600s or DUB_SUBPROCESS_TIMEOUT env var)
        as an independent safety net against hanging child processes.
        """
        if job_id is None:
            job_id = current_job_id.get()
        if cancel_token is None:
            cancel_token = current_cancel_token.get()

        if cancel_token and cancel_token.is_cancelled():
            raise JobCancelledError("Job was cancelled before subprocess execution")

        if timeout is None:
            env_timeout = os.environ.get("DUB_SUBPROCESS_TIMEOUT")
            if env_timeout:
                try:
                    effective_timeout: float | None = float(env_timeout)
                except ValueError:
                    effective_timeout = DEFAULT_SUBPROCESS_TIMEOUT
            else:
                effective_timeout = DEFAULT_SUBPROCESS_TIMEOUT
        else:
            effective_timeout = timeout

        if effective_timeout is not None and effective_timeout <= 0:
            effective_timeout = None

        check = kwargs.pop("check", False)
        text = kwargs.pop("text", True)
        capture_output = kwargs.pop("capture_output", True)
        stdout_arg = kwargs.pop("stdout", None)
        stderr_arg = kwargs.pop("stderr", None)
        stdout = subprocess.PIPE if capture_output else stdout_arg
        stderr = subprocess.PIPE if capture_output else stderr_arg

        start_time = time.monotonic()
        deadline = (start_time + effective_timeout) if effective_timeout is not None else None

        proc = subprocess.Popen(
            cmd,
            stdout=stdout,
            stderr=stderr,
            text=text,
            **kwargs,
        )

        if job_id:
            cls.register_process(job_id, proc)

        try:
            out: Any = ""
            err: Any = ""
            while True:
                if cancel_token and cancel_token.is_cancelled():
                    if job_id:
                        cls.terminate_job(job_id)
                    else:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    raise JobCancelledError("Subprocess aborted by job cancellation")

                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    if job_id:
                        cls.terminate_job(job_id)
                    else:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        out, err = proc.communicate(timeout=1.0)
                    except Exception:
                        out, err = ("", "")
                    raise subprocess.TimeoutExpired(cmd, effective_timeout, output=out, stderr=err)

                if deadline is not None:
                    step_timeout = min(0.25, max(0.01, deadline - now))
                else:
                    step_timeout = 0.25

                try:
                    out, err = proc.communicate(timeout=step_timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue

            if cancel_token and cancel_token.is_cancelled():
                raise JobCancelledError("Subprocess aborted by job cancellation")

            retcode = proc.returncode if proc.returncode is not None else (proc.poll() or 0)
            res = subprocess.CompletedProcess(cmd, retcode, stdout=out, stderr=err)
            if check and retcode != 0:
                raise subprocess.CalledProcessError(retcode, cmd, output=out, stderr=err)
            return res
        finally:
            if job_id:
                cls.unregister_process(job_id, proc)
