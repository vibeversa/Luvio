"""Focused regression tests for Luvio Desktop Phase 1.1 hardening (F-01, F-02, F-03, F-05)."""

from __future__ import annotations

import asyncio
import http.client
import json
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.desktop import run_desktop
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication
from app.studio.server import ShutdownGate, create_server
from app.util.process_manager import SubprocessManager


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


def _start_server(
    tmp_path: Path,
    *,
    allow_http_shutdown: bool = True,
    shutdown_gate: ShutdownGate | None = None,
    sse_stop: threading.Event | None = None,
):
    app = StudioApplication(base_dir=tmp_path, config=MagicMock(google_api_keys=("k",)))
    server = create_server(
        app,
        host="127.0.0.1",
        port=0,
        shutdown_gate=shutdown_gate,
        sse_stop=sse_stop,
        allow_http_shutdown=allow_http_shutdown,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return app, server, port, thread


def _stop_server(app: StudioApplication, server, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    app.close()
    thread.join(timeout=2.0)


class TestGetHostOriginAndCors:
    """F-01 & F-05: Host/Origin checks on GET/OPTIONS and dynamic CORS headers."""

    def test_legitimate_get_api_and_media_without_origin(self, tmp_path: Path) -> None:
        job_dir = tmp_path / "jobs" / "demo"
        (job_dir / "output").mkdir(parents=True)
        v2manifest.save_manifest(
            job_dir,
            v2manifest.JobManifest(job_id="demo", input_path="test.mp4", artifacts={"final": "output/final.mp4"}),
        )
        (job_dir / "output" / "final.mp4").write_bytes(b"mp4data")

        app, server, port, thread = _start_server(tmp_path)
        try:
            for path in ("/api/jobs", "/api/voices", "/media/demo/final"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                assert resp.status == 200, f"{path} returned {resp.status}"
                # No Origin header -> no CORS header emitted (and never hardcoded 8765 or '*').
                assert resp.getheader("Access-Control-Allow-Origin") is None
        finally:
            _stop_server(app, server, thread)

    def test_legitimate_dynamic_port_origin_echoed_without_hardcoded_8765(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=False)
        origin = f"http://127.0.0.1:{port}"
        try:
            assert port != 8765
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/jobs", headers={"Host": f"127.0.0.1:{port}", "Origin": origin})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 200
            assert resp.getheader("Access-Control-Allow-Origin") == origin
            assert resp.getheader("Access-Control-Allow-Origin") != "http://127.0.0.1:8765"
            assert resp.getheader("Access-Control-Allow-Origin") != "*"
            assert resp.getheader("Vary") == "Origin"
        finally:
            _stop_server(app, server, thread)

    def test_invalid_host_rejected_on_api_and_media_get(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=False)
        try:
            for path in ("/api/jobs", "/api/voices", "/api/config", "/media/demo/final"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", path, headers={"Host": f"evil.example:{port}"})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                conn.close()
                assert resp.status == 403, f"{path} returned {resp.status}"
                assert body["code"] == "forbidden_host"
                assert resp.getheader("Access-Control-Allow-Origin") is None
        finally:
            _stop_server(app, server, thread)

    def test_foreign_origin_rejected_on_api_and_media_get(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=False)
        try:
            for path in ("/api/jobs", "/api/voices", "/api/config", "/media/demo/final"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request(
                    "GET",
                    path,
                    headers={"Host": f"127.0.0.1:{port}", "Origin": "http://evil.example"},
                )
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                conn.close()
                assert resp.status == 403, f"{path} returned {resp.status}"
                assert body["code"] == "forbidden_origin"
                assert resp.getheader("Access-Control-Allow-Origin") is None
        finally:
            _stop_server(app, server, thread)

    def test_options_preflight_valid_missing_and_rejected(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=False)
        valid_origin = f"http://localhost:{port}"
        try:
            # 1. Valid same-origin preflight
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("OPTIONS", "/api/jobs", headers={"Host": f"localhost:{port}", "Origin": valid_origin})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 204
            assert resp.getheader("Access-Control-Allow-Origin") == valid_origin
            assert resp.getheader("Vary") == "Origin"
            assert "DELETE" in (resp.getheader("Access-Control-Allow-Methods") or "")

            # 2. Missing Origin preflight -> 204, no ACAO
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("OPTIONS", "/api/jobs", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 204
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # 3. Foreign Origin preflight -> 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("OPTIONS", "/api/jobs", headers={"Host": f"127.0.0.1:{port}", "Origin": "http://evil.example"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 403
            assert body["code"] == "forbidden_origin"
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # 4. Foreign Host preflight -> 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("OPTIONS", "/api/jobs", headers={"Host": f"evil.example:{port}"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 403
            assert body["code"] == "forbidden_host"
        finally:
            _stop_server(app, server, thread)


class TestDesktopHttpShutdownEndpoint:
    """F-02: /api/shutdown disabled in Desktop mode, preserved in standalone mode."""

    def test_desktop_mode_rejects_http_shutdown_and_stays_alive(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=False)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/api/shutdown", body=b"{}", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 403
            assert body["code"] == "desktop_shutdown_disabled"

            # Server must still be serving normally.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/api/voices", headers={"Host": f"127.0.0.1:{port}"})
            resp2 = conn.getresponse()
            resp2.read()
            conn.close()
            assert resp2.status == 200
        finally:
            _stop_server(app, server, thread)

    def test_standalone_mode_preserves_http_shutdown(self, tmp_path: Path) -> None:
        app, server, port, thread = _start_server(tmp_path, allow_http_shutdown=True)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/api/shutdown", body=b"{}", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 200
            assert body["status"] == "shutting_down"
            thread.join(timeout=2.0)
            assert not thread.is_alive()
        finally:
            server.server_close()
            app.close()
            thread.join(timeout=2.0)


class TestDesktopStartupCleanup:
    """F-03: Every startup failure branch cleans up cleanly and preserves the original error."""

    @staticmethod
    def _fake_webview(*, window=None, create_exc: Exception | None = None):
        mod = types.ModuleType("webview")
        mod.settings = {}  # type: ignore[attr-defined]

        def _create_window(*_args, **_kwargs):
            if create_exc is not None:
                raise create_exc
            return window

        mod.create_window = _create_window  # type: ignore[attr-defined]
        mod.start = MagicMock()  # type: ignore[attr-defined]
        return mod

    @staticmethod
    def _fake_window():
        events = types.SimpleNamespace(before_show=[], closing=[])

        class _EventList(list):
            def __iadd__(self, fn):
                self.append(fn)
                return self

        events.before_show = _EventList()
        events.closing = _EventList()
        win = MagicMock()
        win.events = events
        return win

    def test_preferred_port_fails_fallback_succeeds(self, tmp_path: Path) -> None:
        fake_win = self._fake_window()
        fake_wv = self._fake_webview(window=fake_win)
        real_create = create_server
        calls: list[tuple[int, bool]] = []

        def _create(app, host="127.0.0.1", port=0, **kwargs):
            calls.append((port, kwargs.get("allow_http_shutdown", True)))
            if port == 9999:
                raise OSError("port busy")
            return real_create(app, host=host, port=port, **kwargs)

        destroyed = threading.Event()
        fake_win.destroy.side_effect = destroyed.set

        def _start_and_close(debug=False):
            handlers = list(fake_win.events.closing)
            assert handlers
            for handler in handlers:
                assert handler() is False
            assert destroyed.wait(timeout=3.0)
            for handler in handlers:
                assert handler() is True

        fake_wv.start = MagicMock(side_effect=_start_and_close)
        with (
            patch.dict(sys.modules, {"webview": fake_wv}),
            patch("app.desktop.create_server", side_effect=_create),
            patch("app.desktop.StudioApplication", side_effect=lambda **kw: StudioApplication(config=MagicMock(google_api_keys=("k",)), **kw)),
        ):
            rc = run_desktop(base_dir=tmp_path, port=9999)

        assert rc == 0
        assert calls == [(9999, False), (0, False)]

    def test_preferred_and_fallback_both_fail_cleans_up_and_preserves_error(self, tmp_path: Path) -> None:
        fake_wv = self._fake_webview()
        loop = asyncio.new_event_loop()
        backend_thread = MagicMock()
        backend_thread.is_alive.side_effect = [True, False]
        studio_app = MagicMock()

        def _always_fail(*_args, **_kwargs):
            raise OSError("fallback bind failed")

        with (
            patch.dict(sys.modules, {"webview": fake_wv}),
            patch("app.desktop._start_backend_loop", return_value=(loop, backend_thread)),
            patch("app.desktop.StudioApplication", return_value=studio_app),
            patch("app.desktop.create_server", side_effect=_always_fail),
        ):
            with pytest.raises(OSError, match="fallback bind failed"):
                run_desktop(base_dir=tmp_path, port=9999)

        studio_app.close.assert_called_once()
        backend_thread.join.assert_called_once()
        assert loop.is_closed()

    def test_window_creation_none_cleans_up_and_returns_1(self, tmp_path: Path) -> None:
        fake_wv = self._fake_webview(window=None)
        with (
            patch.dict(sys.modules, {"webview": fake_wv}),
            patch("app.desktop.StudioApplication", side_effect=lambda **kw: StudioApplication(config=MagicMock(google_api_keys=("k",)), **kw)),
        ):
            rc = run_desktop(base_dir=tmp_path, port=0)

        assert rc == 1
        fake_wv.start.assert_not_called()

    def test_window_creation_exception_cleans_up_once_and_reraises(self, tmp_path: Path) -> None:
        fake_wv = self._fake_webview(create_exc=RuntimeError("webview boom"))
        studio_app = MagicMock()
        with (
            patch.dict(sys.modules, {"webview": fake_wv}),
            patch("app.desktop.StudioApplication", return_value=studio_app),
        ):
            with pytest.raises(RuntimeError, match="webview boom"):
                run_desktop(base_dir=tmp_path, port=0)

        studio_app.close.assert_called_once()

    def test_cleanup_skips_loop_close_when_backend_thread_still_alive(self, tmp_path: Path) -> None:
        fake_wv = self._fake_webview()
        loop = asyncio.new_event_loop()
        backend_thread = MagicMock()
        backend_thread.is_alive.return_value = True  # Simulates join timeout
        studio_app = MagicMock()

        try:
            with (
                patch.dict(sys.modules, {"webview": fake_wv}),
                patch("app.desktop._start_backend_loop", return_value=(loop, backend_thread)),
                patch("app.desktop.StudioApplication", return_value=studio_app),
                patch("app.desktop.create_server", side_effect=OSError("bind failed")),
            ):
                with pytest.raises(OSError, match="bind failed"):
                    run_desktop(base_dir=tmp_path, port=0)

            studio_app.close.assert_called_once()
            backend_thread.join.assert_called_once()
            assert not loop.is_closed()
        finally:
            loop.close()
