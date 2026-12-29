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
from collections.abc import Sequence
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

SENSITIVE_CLI_FLAGS: frozenset[str] = frozenset(
    {
        "--api-key",
        "--token",
        "--password",
        "--username",
        "--video-password",
        "--ap-password",
        "--ap-username",
        "--cookies",
        "--cookies-from-browser",
        "--header",
        "--add-header",
        "--proxy",
    }
)


def redact_cmd(cmd: Sequence[str]) -> list[str]:
    """Redact sensitive CLI flags from command arguments.

    Only flags matching the explicit sensitive flags allowlist are masked,
    in both '--flag value' and '--flag=value' forms.
    Returns a new list without mutating the input.
    """
    redacted: list[str] = []
    skip_next = False
    for i, arg in enumerate(cmd):
        if skip_next:
            skip_next = False
            continue
        if arg in SENSITIVE_CLI_FLAGS:
            redacted.append(arg)
            if i + 1 < len(cmd):
                redacted.append("***")
                skip_next = True
        elif "=" in arg and arg.startswith("--"):
            flag, _ = arg.split("=", 1)
            if flag in SENSITIVE_CLI_FLAGS:
                redacted.append(f"{flag}=***")
            else:
                redacted.append(arg)
        else:
            redacted.append(arg)
    return redacted


_UNSCOPED_KEY: object = object()


class SubprocessManager:
    """Thread-safe registry of running subprocess.Popen instances by job_id."""

    redact_cmd = staticmethod(redact_cmd)

    _active_procs: dict[Any, set[subprocess.Popen[Any]]] = collections.defaultdict(set)
    _lock = threading.Lock()
    _spawn_cond = threading.Condition(_lock)
    _accepting: bool = True
    _spawning: int = 0

    @classmethod
    def register_process(cls, job_id: Any, proc: subprocess.Popen[Any]) -> None:
        """Register a running Popen handle under a job_id (or unscoped sentinel)."""
        with cls._lock:
            cls._active_procs[job_id].add(proc)

    @classmethod
    def unregister_process(cls, job_id: Any, proc: subprocess.Popen[Any]) -> None:
        """Unregister a completed Popen handle."""
        with cls._lock:
            procs = cls._active_procs.get(job_id)
            if procs:
                procs.discard(proc)
                if not procs:
                    cls._active_procs.pop(job_id, None)

    @classmethod
    def get_processes(cls, job_id: Any) -> list[subprocess.Popen[Any]]:
        """Get list of active Popen instances for a job_id."""
        with cls._lock:
            return list(cls._active_procs.get(job_id, set()))

    @classmethod
    def begin_shutdown(cls, timeout: float = 5.0) -> bool:
        """Atomically reject new subprocess spawns and wait for in-progress spawns to register.

        Returns True only when _accepting is False and _spawning == 0.
        Returns False on timeout; callers MUST NOT call terminate_all() when False.
        Once closed, subprocess admission is never reopened.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with cls._spawn_cond:
            cls._accepting = False
            while cls._spawning > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                cls._spawn_cond.wait(timeout=remaining)
            return True

    @classmethod
    def terminate_all(cls) -> int:
        """Snapshot all registered process keys (including unscoped) and terminate them.

        Precondition: begin_shutdown() has completed cleanly (_accepting is False and _spawning == 0).
        """
        with cls._lock:
            if cls._accepting or cls._spawning > 0:
                raise RuntimeError(
                    "SubprocessManager.terminate_all() requires completed begin_shutdown() "
                    f"(_accepting={cls._accepting}, _spawning={cls._spawning})"
                )
            keys = list(cls._active_procs.keys())

        total = 0
        for key in keys:
            total += cls.terminate_job(key)
        return total

    @classmethod
    def terminate_job(cls, job_id: Any) -> int:
        """Terminate all child processes for a job_id.

        On Windows, invokes taskkill /F /T to terminate child process trees cleanly.
        Returns the count of processes targeted.
        """
        procs = cls.get_processes(job_id)
        if not procs:
            return 0

        label = "<unscoped>" if job_id is _UNSCOPED_KEY else str(job_id)
        logger.info("Terminating %d subprocess(es) for job %s", len(procs), label)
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
                logger.warning("Error terminating process %s for job %s: %s", getattr(proc, "pid", None), label, exc)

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

        redacted_cmd = redact_cmd(cmd)

        effective_key: Any = job_id if job_id else _UNSCOPED_KEY
        proc: subprocess.Popen[Any] | None = None
        registered = False

        with cls._spawn_cond:
            if not cls._accepting:
                raise JobCancelledError("Subprocess creation rejected: shutdown in progress")
            cls._spawning += 1

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=stdout,
                stderr=stderr,
                text=text,
                **kwargs,
            )
            try:
                with cls._lock:
                    cls._active_procs[effective_key].add(proc)
                    registered = True
            except BaseException:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                raise
        finally:
            with cls._spawn_cond:
                cls._spawning -= 1
                if cls._spawning == 0:
                    cls._spawn_cond.notify_all()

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
                    timeout_val = effective_timeout if effective_timeout is not None else 0.0
                    raise subprocess.TimeoutExpired(redacted_cmd, timeout_val, output=out, stderr=err)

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
            res = subprocess.CompletedProcess(redacted_cmd, retcode, stdout=out, stderr=err)
            if check and retcode != 0:
                raise subprocess.CalledProcessError(retcode, redacted_cmd, output=out, stderr=err)
            return res
        finally:
            if registered and proc is not None:
                cls.unregister_process(effective_key, proc)
