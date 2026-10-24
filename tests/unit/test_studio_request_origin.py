"""Unit tests for request-origin and Host protection on mutating routes (POST and DELETE)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from app.studio.application import StudioApplication
from app.studio.server import create_server, verify_host_and_origin


@pytest.fixture
def studio_server(tmp_path):
    app = StudioApplication(base_dir=tmp_path)
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", port, app, tmp_path

    server.shutdown()
    server.server_close()
    app.close()


class TestVerifyHostAndOriginHelper:
    """Direct tests for the verify_host_and_origin pure verification helper."""

    def test_loopback_hosts_accepted(self):
        for h in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
            allowed, msg, code = verify_host_and_origin({"Host": h}, ("127.0.0.1", 8765))
            assert allowed, f"{h} should be allowed: {msg}"
            assert code is None

    def test_missing_origin_allowed(self):
        allowed, msg, code = verify_host_and_origin({"Host": "127.0.0.1:8765"}, ("127.0.0.1", 8765))
        assert allowed
        assert code is None

    def test_valid_http_origin_allowed(self):
        for orig in ("http://127.0.0.1:8765", "http://localhost:8765", "http://[::1]:8765"):
            allowed, msg, code = verify_host_and_origin(
                {"Host": "127.0.0.1:8765", "Origin": orig},
                ("127.0.0.1", 8765),
            )
            assert allowed, f"{orig} should be allowed: {msg}"

    def test_foreign_host_rejected(self):
        for bad_host in ("evil.com:8765", "attacker.com", "127.0.0.1:9999", "localhost:9999", "example.com:8765"):
            allowed, msg, code = verify_host_and_origin({"Host": bad_host}, ("127.0.0.1", 8765))
            assert not allowed
            assert code == "forbidden_host"

    def test_foreign_origin_rejected(self):
        for bad_orig in (
            "http://evil.com",
            "http://evil.com:8765",
            "https://127.0.0.1:8765",
            "https://localhost:8765",
            "ftp://127.0.0.1:8765",
        ):
            allowed, msg, code = verify_host_and_origin(
                {"Host": "127.0.0.1:8765", "Origin": bad_orig},
                ("127.0.0.1", 8765),
            )
            assert not allowed
            assert code == "forbidden_origin"

    def test_non_loopback_bind_address_accepted(self):
        bind_host = "192.168.1.100"
        server_addr = (bind_host, 8765)
        # Bind address allowed
        allowed, _, _ = verify_host_and_origin({"Host": f"{bind_host}:8765"}, server_addr)
        assert allowed

        # Bind address Origin allowed
        allowed, _, _ = verify_host_and_origin(
            {"Host": f"{bind_host}:8765", "Origin": f"http://{bind_host}:8765"},
            server_addr,
        )
        assert allowed

        # Loopback still allowed alongside bind host
        allowed, _, _ = verify_host_and_origin({"Host": "127.0.0.1:8765"}, server_addr)
        assert allowed

        # Different IP rejected
        allowed, _, code = verify_host_and_origin({"Host": "192.168.1.200:8765"}, server_addr)
        assert not allowed
        assert code == "forbidden_host"


class TestStudioServerOriginProtection:
    """End-to-end HTTP tests verifying origin protection on mutating vs read-only routes."""

    def test_allowed_loopback_host_with_and_without_origin(self, studio_server):
        base_url, port, _, _ = studio_server

        # 1. Without Origin header -> allowed (reaches POST handler, returns 400 for missing fields, not 403)
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=b"{}",
            headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{port}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 400
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] == "missing_source"

        # 2. With matching Origin header -> allowed
        req2 = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Host": f"localhost:{port}",
                "Origin": f"http://localhost:{port}",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req2)
        assert exc2.value.code == 400

    def test_foreign_host_rejected_on_post(self, studio_server):
        base_url, port, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=b"{}",
            headers={"Content-Type": "application/json", "Host": f"attacker.com:{port}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 403
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] == "forbidden_host"

    def test_foreign_origin_rejected_on_post(self, studio_server):
        base_url, port, _, _ = studio_server
        req = urllib.request.Request(
            f"{base_url}/api/jobs",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Host": f"127.0.0.1:{port}",
                "Origin": "http://evil.com",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 403
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] == "forbidden_origin"

    def test_check_applies_to_delete(self, studio_server):
        base_url, port, _, _ = studio_server
        # Foreign Host on DELETE
        req = urllib.request.Request(
            f"{base_url}/api/jobs/job-1?confirm=job-1",
            headers={"Host": f"attacker.com:{port}"},
            method="DELETE",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 403
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] == "forbidden_host"

        # Foreign Origin on DELETE
        req2 = urllib.request.Request(
            f"{base_url}/api/jobs/job-1?confirm=job-1",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "http://evil.com"},
            method="DELETE",
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req2)
        assert exc2.value.code == 403
        body2 = json.loads(exc2.value.read().decode("utf-8"))
        assert body2["code"] == "forbidden_origin"

    def test_check_applies_to_legacy_post_delete_alias(self, studio_server):
        base_url, port, _, _ = studio_server
        # Foreign Host on POST .../delete
        req = urllib.request.Request(
            f"{base_url}/api/jobs/job-1/delete?confirm=job-1",
            data=b"{}",
            headers={"Content-Type": "application/json", "Host": f"attacker.com:{port}"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 403
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] == "forbidden_host"

        # Foreign Origin on POST .../delete
        req2 = urllib.request.Request(
            f"{base_url}/api/jobs/job-1/delete?confirm=job-1",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Host": f"127.0.0.1:{port}",
                "Origin": "http://evil.com",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req2)
        assert exc2.value.code == 403
        body2 = json.loads(exc2.value.read().decode("utf-8"))
        assert body2["code"] == "forbidden_origin"

    def test_get_routes_unaffected_by_origin_and_host(self, studio_server):
        base_url, port, _, _ = studio_server
        # GET with foreign host and foreign origin -> allowed (returns 200)
        req = urllib.request.Request(
            f"{base_url}/static/studio.css",
            headers={"Host": f"attacker.com:{port}", "Origin": "http://evil.com"},
            method="GET",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            content = resp.read().decode("utf-8")
            assert len(content) > 0
