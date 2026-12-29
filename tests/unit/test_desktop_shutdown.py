"""Focused offline unit tests for Phase 1 Desktop shutdown & admission safety."""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.desktop import DesktopShutdownCoordinator, wait_for_task
from app.studio.application import StudioApplication
from app.studio.server import ShutdownGate, create_server
from app.util.process_manager import _UNSCOPED_KEY, JobCancelledError, SubprocessManager


@pytest.fixture(autouse=True)
def _reset_subprocess_manager():
    """Ensure SubprocessManager state is reset between tests."""
    with SubprocessManager._spawn_cond:
        SubprocessManager._accepting = True
        SubprocessManager._spawning = 0
        SubprocessManager._active_procs.clear()
    yield
    with SubprocessManager._spawn_cond:
        SubprocessManager._accepting = True
        SubprocessManager._spawning = 0
        SubprocessManager._active_procs.clear()


class TestShutdownGate:
    def test_try_enter_exit_and_wait_drained(self) -> None:
        gate = ShutdownGate()
        assert gate.try_enter() is True
        assert gate.in_flight == 1

        gate.close()
        assert gate.try_enter() is False
        assert gate.wait_drained(timeout=0.05) is False

        gate.exit()
        assert gate.in_flight == 0
        assert gate.wait_drained(timeout=0.5) is True

    def test_reopen_allows_admission_again(self) -> None:
        gate = ShutdownGate()
        gate.close()
        assert gate.try_enter() is False
        gate.reopen()
        assert gate.try_enter() is True
        gate.exit()
        assert gate.in_flight == 0


class TestSubprocessManagerShutdown:
    def test_terminate_all_rejects_before_begin_shutdown(self) -> None:
        with pytest.raises(RuntimeError, match="begin_shutdown"):
            SubprocessManager.terminate_all()

    def test_begin_shutdown_rejects_new_spawns(self) -> None:
        assert SubprocessManager.begin_shutdown(timeout=1.0) is True
        with pytest.raises(JobCancelledError):
            SubprocessManager.run_tracked([sys.executable, "-c", "print('hi')"], job_id="j1")

    def test_terminate_all_rejects_when_spawning_nonzero(self) -> None:
        with SubprocessManager._spawn_cond:
            SubprocessManager._accepting = False
            SubprocessManager._spawning = 1
        with pytest.raises(RuntimeError, match="_spawning=1"):
            SubprocessManager.terminate_all()

    def test_unscoped_process_registered_and_terminated(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            SubprocessManager.register_process(_UNSCOPED_KEY, proc)
            assert SubprocessManager.begin_shutdown(timeout=1.0) is True
            count = SubprocessManager.terminate_all()
            assert count == 1
            proc.wait(timeout=3.0)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_begin_shutdown_waits_for_concurrent_spawn(self) -> None:
        in_popen = threading.Event()
        release_popen = threading.Event()
        real_popen = subprocess.Popen
        spawned: list[subprocess.Popen[str]] = []

        def slow_popen(*args, **kwargs):
            in_popen.set()
            release_popen.wait(timeout=2.0)
            p = real_popen(*args, **kwargs)
            spawned.append(p)
            return p

        def worker():
            try:
                SubprocessManager.run_tracked(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    job_id=None,
                )
            except Exception:
                pass

        with patch("app.util.process_manager.subprocess.Popen", side_effect=slow_popen):
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            assert in_popen.wait(timeout=2.0)

            # While Popen is in flight, begin_shutdown times out cleanly.
            assert SubprocessManager.begin_shutdown(timeout=0.05) is False
            with pytest.raises(RuntimeError):
                SubprocessManager.terminate_all()

            release_popen.set()
            assert SubprocessManager.begin_shutdown(timeout=2.0) is True
            assert SubprocessManager.terminate_all() == 1
            t.join(timeout=3.0)

        for p in spawned:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=2.0)

    def test_registration_failure_kills_and_decrements_spawning(self) -> None:
        proc = MagicMock()
        proc.poll.return_value = None

        class BoomDict(dict):
            def __getitem__(self, key):
                raise MemoryError("boom")

        old_procs = SubprocessManager._active_procs
        try:
            with patch("app.util.process_manager.subprocess.Popen", return_value=proc):
                SubprocessManager._active_procs = BoomDict()  # type: ignore[assignment]
                with pytest.raises(MemoryError, match="boom"):
                    SubprocessManager.run_tracked([sys.executable, "-c", "pass"], job_id="j1")
        finally:
            SubprocessManager._active_procs = old_procs

        proc.kill.assert_called_once()
        proc.wait.assert_called_once()
        assert SubprocessManager._spawning == 0


class TestWaitForTask:
    def test_waits_for_concurrent_future(self) -> None:
        fut: concurrent.futures.Future[int] = concurrent.futures.Future()
        timer = threading.Timer(0.05, lambda: fut.set_result(42))
        timer.start()
        try:
            assert wait_for_task(fut, None, timeout=1.0) is True
        finally:
            timer.cancel()

    def test_waits_for_asyncio_task_from_other_thread(self) -> None:
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        holder: dict[str, asyncio.Task[None]] = {}

        def _run() -> None:
            asyncio.set_event_loop(loop)

            async def _sleeper() -> None:
                await asyncio.sleep(0.05)

            holder["task"] = loop.create_task(_sleeper())
            ready.set()
            loop.run_forever()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        try:
            assert ready.wait(timeout=2.0)
            assert wait_for_task(holder["task"], loop, timeout=1.0) is True
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2.0)
            loop.close()


class TestHttpServerGateAndSSE:
    def test_gated_routes_return_503_when_closed_and_sse_exits(self, tmp_path: Path) -> None:
        loop = asyncio.new_event_loop()
        app = StudioApplication(base_dir=tmp_path, loop=loop, config=MagicMock(google_api_keys=("k",)))
        gate = ShutdownGate()
        sse_stop = threading.Event()
        server = create_server(app, host="127.0.0.1", port=0, shutdown_gate=gate, sse_stop=sse_stop)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            gate.close()
            for method, path in [
                ("POST", "/api/jobs"),
                ("POST", "/api/jobs/demo/pause"),
                ("POST", "/api/jobs/demo/cancel"),
                ("POST", "/api/upload?filename=a.mp4"),
                ("GET", "/api/inspect?path=/tmp/nope.mp4"),
                ("GET", "/media/demo/thumbnail"),
                ("DELETE", "/api/jobs/demo?confirm=demo"),
                ("POST", "/api/config"),
            ]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request(method, path, body=b"{}", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                conn.close()
                assert resp.status == 503, f"{method} {path} returned {resp.status}"
                assert body["code"] == "server_shutting_down"
        finally:
            sse_stop.set()
            server.shutdown()
            server.server_close()
            app.close()
            loop.close()
            t.join(timeout=2.0)

    def test_sse_stream_exits_promptly_on_sse_stop(self, tmp_path: Path) -> None:
        loop = asyncio.new_event_loop()
        app = StudioApplication(base_dir=tmp_path, loop=loop, config=MagicMock(google_api_keys=("k",)))
        job_dir = tmp_path / "jobs" / "sse-job"
        job_dir.mkdir(parents=True)
        (job_dir / "manifest.json").write_text(json.dumps({"job_id": "sse-job", "status": "SOURCE_READY"}))
        sse_stop = threading.Event()
        server = create_server(app, host="127.0.0.1", port=0, sse_stop=sse_stop)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/jobs/sse-job/events", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 200
            start = time.monotonic()
            sse_stop.set()
            _ = resp.read()
            elapsed = time.monotonic() - start
            conn.close()
            assert elapsed < 2.0
        finally:
            sse_stop.set()
            server.shutdown()
            server.server_close()
            app.close()
            loop.close()
            t.join(timeout=2.0)


class TestDesktopShutdownCoordinator:
    def _make_harness(self, tmp_path: Path):
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        assert ready.wait(timeout=2.0)
        app = StudioApplication(base_dir=tmp_path, loop=loop, config=MagicMock(google_api_keys=("k",)))
        gate = ShutdownGate()
        sse_stop = threading.Event()
        server = create_server(app, host="127.0.0.1", port=0, shutdown_gate=gate, sse_stop=sse_stop)
        http_thread = threading.Thread(target=server.serve_forever, daemon=True)
        http_thread.start()
        return loop, thread, app, gate, sse_stop, server, http_thread

    def test_idle_shutdown_is_clean(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
        )
        assert coord.request_shutdown() is True
        assert coord.last_status == "clean"
        assert loop.is_closed()
        assert not thread.is_alive()
        http_thread.join(timeout=2.0)

    def test_cancel_confirmation_changes_nothing(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        fut: concurrent.futures.Future[None] = concurrent.futures.Future()
        app._active_tasks["job-1"] = fut
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            confirm_active_jobs=lambda _ids: False,
        )
        try:
            assert coord.request_shutdown() is False
            assert coord.last_status == "cancelled_by_user"
            assert not gate.is_closing
            assert not sse_stop.is_set()
            assert not loop.is_closed()
        finally:
            fut.set_result(None)
            sse_stop.set()
            server.shutdown()
            server.server_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            app.close()
            loop.close()
            http_thread.join(timeout=2.0)

    def test_http_drain_timeout_aborts_without_partial_teardown(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        assert gate.try_enter() is True
        notices: list[str] = []
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            http_drain_timeout=0.05,
            on_notice=notices.append,
        )
        try:
            assert coord.request_shutdown() is False
            assert coord.last_status == "http_drain_timeout"
            assert not gate.is_closing
            assert not sse_stop.is_set()
            assert SubprocessManager._accepting is True
            assert not loop.is_closed()
            assert notices
        finally:
            gate.exit()
            sse_stop.set()
            server.shutdown()
            server.server_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            app.close()
            loop.close()
            http_thread.join(timeout=2.0)

    def test_subprocess_drain_timeout_never_closes_loop(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            subprocess_drain_timeout=0.05,
        )
        with SubprocessManager._spawn_cond:
            SubprocessManager._spawning = 1
        try:
            assert coord.request_shutdown() is False
            assert coord.last_status == "subprocess_drain_timeout"
            assert coord.shutdown_blocked is True
            assert SubprocessManager._accepting is False
            assert not loop.is_closed()
        finally:
            with SubprocessManager._spawn_cond:
                SubprocessManager._spawning = 0
                SubprocessManager._spawn_cond.notify_all()
            assert coord.request_shutdown() is True
            assert loop.is_closed()
            http_thread.join(timeout=2.0)

    def test_concurrent_shutdown_requests_do_not_overlap(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        entered_confirm = threading.Event()
        release_confirm = threading.Event()
        confirm_calls = 0
        fut: concurrent.futures.Future[None] = concurrent.futures.Future()
        app._active_tasks["job-1"] = fut

        def _confirm(_ids: list[str]) -> bool:
            nonlocal confirm_calls
            confirm_calls += 1
            entered_confirm.set()
            release_confirm.wait(timeout=2.0)
            return False

        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            confirm_active_jobs=_confirm,
        )
        results: list[bool] = []
        t1 = threading.Thread(target=lambda: results.append(coord.request_shutdown()), daemon=True)
        try:
            t1.start()
            assert entered_confirm.wait(timeout=2.0)

            # Second concurrent close call must return immediately without re-entering.
            assert coord.request_shutdown() is False
            assert coord.last_status == "shutdown_in_progress"
            assert confirm_calls == 1

            release_confirm.set()
            t1.join(timeout=2.0)
            assert results == [False]
            assert coord._in_progress is False
        finally:
            release_confirm.set()
            t1.join(timeout=2.0)
            fut.set_result(None)
            sse_stop.set()
            server.shutdown()
            server.server_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            app.close()
            loop.close()
            http_thread.join(timeout=2.0)

    def test_guard_released_and_retry_succeeds_after_http_drain_timeout(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        assert gate.try_enter() is True
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            http_drain_timeout=0.05,
        )
        assert coord.request_shutdown() is False
        assert coord.last_status == "http_drain_timeout"
        assert coord._in_progress is False

        gate.exit()
        assert coord.request_shutdown() is True
        assert coord.last_status == "clean"
        assert coord.request_shutdown() is True  # Repeated close after completion is safe.
        assert loop.is_closed()
        http_thread.join(timeout=2.0)

    def test_coordinator_internal_pause_runs_after_gate_closure(self, tmp_path: Path) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        fut: concurrent.futures.Future[None] = concurrent.futures.Future()
        app._active_tasks["job-pause"] = fut
        paused: list[str] = []

        def _fake_pause(jid: str) -> bool:
            assert gate.is_closing is True
            paused.append(jid)
            fut.set_result(None)
            return True

        app.pause_job = _fake_pause  # type: ignore[method-assign]
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            confirm_active_jobs=lambda _ids: True,
        )
        assert coord.request_shutdown() is True
        assert paused == ["job-pause"]
        assert coord.last_status == "clean"
        assert loop.is_closed()
        http_thread.join(timeout=2.0)

    @pytest.mark.parametrize("action", ["pause", "cancel"])
    def test_admitted_http_pause_cancel_drains_before_snapshot(self, tmp_path: Path, action: str) -> None:
        loop, thread, app, gate, sse_stop, server, http_thread = self._make_harness(tmp_path)
        port = server.server_address[1]
        in_handler = threading.Event()
        release_handler = threading.Event()
        finished_handler = threading.Event()

        def _slow_control(_jid: str) -> bool:
            in_handler.set()
            release_handler.wait(timeout=2.0)
            finished_handler.set()
            return True

        if action == "pause":
            app.pause_job = _slow_control  # type: ignore[method-assign]
        else:
            app.cancel_job = _slow_control  # type: ignore[method-assign]

        def _send() -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", f"/api/jobs/demo/{action}", body=b"{}", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            return resp.status

        statuses: list[int] = []
        req_thread = threading.Thread(target=lambda: statuses.append(_send()), daemon=True)
        req_thread.start()
        assert in_handler.wait(timeout=2.0)

        # Release the in-flight HTTP pause/cancel slightly after shutdown closes the gate.
        threading.Timer(0.05, release_handler.set).start()
        coord = DesktopShutdownCoordinator(
            studio_app=app,
            server=server,
            loop=loop,
            backend_thread=thread,
            shutdown_gate=gate,
            sse_stop=sse_stop,
            http_drain_timeout=2.0,
        )
        assert coord.request_shutdown() is True
        assert finished_handler.is_set()
        req_thread.join(timeout=2.0)
        assert statuses == [200]
        assert coord.last_status == "clean"
        http_thread.join(timeout=2.0)
