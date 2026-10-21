"""Fail-closed behaviour of scripts/studio_destructive_guard.js.

Regression coverage for a real incident: a verification script armed a `fetch`
stub meant to intercept `POST .../cancel` and `POST .../delete`, then a Delete
button was really clicked. The endpoint is actually `DELETE /api/jobs/<id>`,
which matched no pattern, so the request fell through the stub and a real job
on disk was destroyed.

The guard is JavaScript because that is where a browser-side verification
script runs, so it is executed here under Node against a `fetch` that records
anything reaching the network layer. A test passes only if the guard both
refuses the unmatched request *and* keeps it off the wire.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "studio_destructive_guard.js"

NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is required to execute the browser-side guard")

# Scenarios run inside Node; each returns a JSON-serialisable result.
HARNESS = textwrap.dedent(
    """
    const fs = require('fs');
    const path = require('path');
    const guardPath = process.argv[2];
    const scenario = process.argv[3];

    // Anything that reaches this recorder escaped the guard and hit the network.
    const escaped = [];
    const fakeResponse = () => ({
      ok: true, status: 200, json: async () => ({ ok: true, real: true }),
    });

    globalThis.fetch = function realNetworkFetch(input, init) {
      const url = typeof input === 'string' ? input : String(input && input.url);
      const method = (init && init.method) || (input && input.method) || 'GET';
      escaped.push(method + ' ' + url);
      return Promise.resolve(fakeResponse());
    };

    // Minimal Response for the guard's synthetic replies.
    globalThis.Response = class {
      constructor(body, opts) { this._body = body; this.status = (opts && opts.status) || 200; }
      async json() { return JSON.parse(this._body); }
    };

    globalThis.XMLHttpRequest = function () {};
    globalThis.XMLHttpRequest.prototype.open = function (m, u) { escaped.push('XHR ' + m + ' ' + u); };
    // Node >= 21 defines `navigator` as a read-only getter, so a plain
    // assignment would silently no-op and the beacon scenario would "pass"
    // because sendBeacon did not exist at all.
    Object.defineProperty(globalThis, 'navigator', {
      value: { sendBeacon: function (u) { escaped.push('BEACON POST ' + u); return true; } },
      configurable: true,
      writable: true,
    });

    require(guardPath);

    const out = { escaped };
    const attempt = (fn) => {
      try { const v = fn(); out.threw = false; out.value = v && v.then ? 'promise' : (v === undefined ? null : v); }
      catch (e) { out.threw = true; out.name = e.name; out.code = e.code; out.destructive = e.destructive; out.message = String(e.message); }
    };

    if (scenario === 'intercepted_delete_never_reaches_network') {
      const g = installDestructiveGuard({
        expect: [/\\/api\\/jobs\\/[^/]+\\/cancel$/, /\\/api\\/jobs\\/[^/]+$/],
        passthrough: [/^\\/api\\//],
      });
      attempt(() => fetch('/api/jobs/demo', { method: 'DELETE' }));
      out.records = g.records;
      out.armed = g.armed;
      out.transports = g.transports;
    } else if (scenario === 'unmatched_destructive_throws') {
      // The exact incident: the endpoint shape the script did not anticipate.
      installDestructiveGuard({
        expect: [/\\/api\\/jobs\\/[^/]+\\/cancel$/, /\\/api\\/jobs\\/[^/]+\\/delete$/],
        passthrough: [/^\\/api\\//],
      });
      attempt(() => fetch('/api/jobs/demo', { method: 'DELETE' }));
    } else if (scenario === 'unmatched_destructive_throws_under_passthrough') {
      // A permissive passthrough must not become a way to wave through a delete.
      installDestructiveGuard({ expect: [/nothing-matches-this/], passthrough: [/./] });
      attempt(() => fetch('/api/jobs/demo/cancel', { method: 'POST' }));
    } else if (scenario === 'unmatched_read_throws_too') {
      installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [] });
      attempt(() => fetch('/api/jobs'));
    } else if (scenario === 'passthrough_read_is_allowed') {
      const g = installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [/^\\/api\\//] });
      attempt(() => fetch('/api/jobs'));
      out.records = g.records;
    } else if (scenario === 'xhr_unmatched_destructive_throws') {
      installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [/^\\/api\\//] });
      attempt(() => new XMLHttpRequest().open('DELETE', '/api/jobs/demo'));
    } else if (scenario === 'beacon_unmatched_destructive_throws') {
      installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [/^\\/api\\//] });
      attempt(() => navigator.sendBeacon('/api/jobs/demo/delete'));
    } else if (scenario === 'install_requires_expect') {
      attempt(() => installDestructiveGuard({ passthrough: [/./] }));
    } else if (scenario === 'strict_false_rejected') {
      attempt(() => installDestructiveGuard({ expect: [/x/], strict: false }));
    } else if (scenario === 'disarm_restores_originals') {
      const before = globalThis.fetch;
      const g = installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [/^\\/api\\//] });
      out.changedDuringArm = globalThis.fetch !== before;
      g.disarm();
      out.restored = globalThis.fetch === before;
      out.apiCleared = globalThis.__destructiveGuard === undefined;
    } else if (scenario === 'double_install_throws') {
      installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [] });
      attempt(() => installDestructiveGuard({ expect: [/\\/cancel$/], passthrough: [] }));
    } else {
      throw new Error('unknown scenario: ' + scenario);
    }

    // Give any un-awaited promise a turn to settle before reporting.
    setTimeout(() => { console.log(JSON.stringify(out)); }, 10);
    """
)


def run_scenario(scenario: str) -> dict:
    """Execute one guard scenario under Node and return its JSON result."""
    assert NODE is not None
    with tempfile.TemporaryDirectory() as tmp_dir:
        harness_path = Path(tmp_dir) / "_destructive_guard_harness.js"
        harness_path.write_text(HARNESS, encoding="utf-8")
        proc = subprocess.run(
            [NODE, str(harness_path), str(GUARD), scenario],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO),
        )

    assert proc.returncode == 0, f"node harness failed for {scenario}:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@requires_node
def test_guard_file_exists() -> None:
    assert GUARD.is_file(), "scripts/studio_destructive_guard.js is missing"


@requires_node
def test_expected_destructive_request_is_intercepted_and_never_sent() -> None:
    """A listed destructive request is answered locally and stays off the wire."""
    result = run_scenario("intercepted_delete_never_reaches_network")

    assert result["threw"] is False
    assert result["escaped"] == [], "the intercepted DELETE reached the network layer"
    assert result["armed"] is True
    assert "fetch" in result["transports"]
    assert result["records"] == [
        {
            "transport": "fetch",
            "method": "DELETE",
            "url": "/api/jobs/demo",
            "at": result["records"][0]["at"],
        }
    ]


@requires_node
def test_unmatched_destructive_request_throws_instead_of_reaching_network() -> None:
    """The regression: DELETE /api/jobs/<id> when only /cancel and /delete were expected."""
    result = run_scenario("unmatched_destructive_throws")

    assert result["threw"] is True, "an unmatched destructive request was allowed through"
    assert result["code"] == "DESTRUCTIVE_GUARD_REFUSED"
    assert result["destructive"] is True
    assert result["escaped"] == [], "the refused DELETE reached the network layer"
    assert "REFUSED" in result["message"]
    assert "DELETE /api/jobs/demo" in result["message"]


@requires_node
def test_permissive_passthrough_cannot_smuggle_a_destructive_request() -> None:
    """`passthrough: [/./]` matches everything, so it must not defeat refusal."""
    result = run_scenario("unmatched_destructive_throws_under_passthrough")

    assert result["threw"] is True
    assert result["code"] == "DESTRUCTIVE_GUARD_REFUSED"
    assert result["escaped"] == []


@requires_node
def test_unmatched_read_request_also_throws() -> None:
    """Fail closed applies to unlisted reads too: enumerate your traffic."""
    result = run_scenario("unmatched_read_throws_too")

    assert result["threw"] is True
    assert result["escaped"] == []


@requires_node
def test_declared_passthrough_read_is_still_allowed() -> None:
    """The guard must remain usable: declared read-only traffic goes through."""
    result = run_scenario("passthrough_read_is_allowed")

    assert result["threw"] is False
    assert result["escaped"] == ["GET /api/jobs"]
    assert result["records"] == []


@requires_node
def test_unmatched_destructive_xhr_throws() -> None:
    result = run_scenario("xhr_unmatched_destructive_throws")

    assert result["threw"] is True
    assert result["code"] == "DESTRUCTIVE_GUARD_REFUSED"
    assert result["escaped"] == []


@requires_node
def test_unmatched_destructive_send_beacon_throws() -> None:
    result = run_scenario("beacon_unmatched_destructive_throws")

    assert result["threw"] is True
    assert result["code"] == "DESTRUCTIVE_GUARD_REFUSED"
    assert result["escaped"] == []


@requires_node
def test_install_refuses_an_empty_expect_list() -> None:
    """Without an explicit expect list there is nothing to fail against."""
    result = run_scenario("install_requires_expect")

    assert result["threw"] is True
    assert "expect" in result["message"]


@requires_node
def test_strict_false_is_rejected() -> None:
    """There is no opt-out; the fail-closed rule is not configurable."""
    result = run_scenario("strict_false_rejected")

    assert result["threw"] is True
    assert "fail-closed" in result["message"]


@requires_node
def test_disarm_restores_the_original_transports() -> None:
    result = run_scenario("disarm_restores_originals")

    assert result["changedDuringArm"] is True
    assert result["restored"] is True
    assert result["apiCleared"] is True


@requires_node
def test_double_install_throws_rather_than_double_wrapping() -> None:
    result = run_scenario("double_install_throws")

    assert result["threw"] is True
    assert "already armed" in result["message"]
