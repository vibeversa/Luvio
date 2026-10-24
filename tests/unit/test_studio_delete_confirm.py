"""The Delete type-to-confirm gate cannot be bypassed by a wrong string.

Delete is the only irreversible Studio action: `StudioApplication.delete_job()`
hard-unlinks the job directory, the source video and the rendered output via
`Path.unlink()`, with no Recycle Bin and no undo. The client therefore refuses
to fire the request until the user has retyped the job id exactly.

Two layers are covered:

1. The comparison itself, executed under Node against the file the app actually
   serves (`app/studio/static/studio_delete_confirm.js`), so the tested rule is
   the shipped rule rather than a copy of it.
2. The wiring in `studio.js` — that `deleteJob()` re-verifies the string at the
   point of firing, and that the request is issued only after that check.

Written as a table of (typed, expected) pairs: empty, partial, case-shifted,
whitespace-padded and trailing-content strings must all fail, and only the exact
match may pass.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CONFIRM_JS = REPO / "app" / "studio" / "static" / "studio_delete_confirm.js"
STUDIO_JS = REPO / "app" / "studio" / "static" / "studio.js"

NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is required to execute the browser-side rule")

# The job id used throughout: mixed case, digits and an underscore, so any
# accidental case folding or trimming shows up as a false pass.
JOB_ID = "Demo_Job-42"

# (typed, expected, should_match, why)
MATCH_CASES = [
    (JOB_ID, JOB_ID, True, "exact match is accepted"),
    ("", JOB_ID, False, "empty string is refused"),
    ("   ", JOB_ID, False, "whitespace-only is refused"),
    ("Demo", JOB_ID, False, "partial prefix is refused"),
    ("Demo_Job", JOB_ID, False, "truncated at the underscore is refused"),
    ("Demo_Job-4", JOB_ID, False, "one character short is refused"),
    ("Demo_Job-42 ", JOB_ID, False, "trailing space is refused (no trimming)"),
    (" Demo_Job-42", JOB_ID, False, "leading space is refused (no trimming)"),
    ("demo_job-42", JOB_ID, False, "case-folded is refused (no case folding)"),
    ("DEMO_JOB-42", JOB_ID, False, "upper-cased is refused"),
    ("Demo_Job-42x", JOB_ID, False, "extra trailing character is refused"),
    ("xDemo_Job-42", JOB_ID, False, "extra leading character is refused"),
    ("Demo_Job-43", JOB_ID, False, "wrong id is refused"),
    ("Demo_Job-42\n", JOB_ID, False, "trailing newline is refused"),
    (JOB_ID, "", False, "nothing to confirm against is refused"),
    (JOB_ID, None, False, "null expected is refused"),
    (None, JOB_ID, False, "null input is refused, not coerced"),
    (42, JOB_ID, False, "non-string input is refused, not coerced"),
    (JOB_ID, 42, False, "stringified numeric expected does not match"),
]


def _write_payload(data: object) -> str:
    """Write a JSON payload to a per-run temp file and return its path."""
    fd, path = tempfile.mkstemp(prefix="_delete_confirm_payload_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


@requires_node
def test_studio_js_parses() -> None:
    """A syntax error in studio.js silently kills the entire controller.

    This happened once while adding the type-to-confirm gate: a duplicated
    `async` keyword left the page with no `loadJobList`, an empty dashboard and
    no visible error beyond one console line. Every UI change is verified
    through this file, so it is parsed on every run.
    """
    assert NODE is not None
    proc = subprocess.run(
        [NODE, "--check", str(STUDIO_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"studio.js has a syntax error:\n{proc.stderr}"


@requires_node
def test_confirm_rule_parses() -> None:
    assert NODE is not None
    proc = subprocess.run(
        [NODE, "--check", str(CONFIRM_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"studio_delete_confirm.js has a syntax error:\n{proc.stderr}"


def _run_node(harness: str, *args: str) -> list[dict]:
    """Run a Node harness with JSON payloads passed via a file, not argv.

    Windows argument quoting mangles embedded JSON quotes, so the payload is
    written next to the harness and passed as a path.
    """
    assert NODE is not None
    with tempfile.TemporaryDirectory(prefix="_delete_confirm_tmp_") as tmp_dir:
        harness_path = Path(tmp_dir) / "harness.js"
        harness_path.write_text(harness, encoding="utf-8")
        try:
            proc = subprocess.run(
                [NODE, str(harness_path), *args],
                capture_output=True,
                text=True,
                timeout=60,
                cwd=str(REPO),
            )
        finally:
            for arg in args:
                if isinstance(arg, str) and arg.endswith(".json") and Path(arg).is_file():
                    try:
                        Path(arg).unlink(missing_ok=True)
                    except OSError:
                        pass
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


MATCH_HARNESS = textwrap.dedent(
    r"""
    const fs = require('fs');
    const confirm = require(process.argv[2]);
    const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

    const out = cases.map((c) => ({
      why: c.why,
      matches: confirm.deleteConfirmMatches(c.typed, c.expected),
      canCommit: confirm.canCommitDelete(c.typed, c.expected),
    }));

    // The identifier the user must retype comes from the job, not from a
    // field on the page, so a crafted manifest cannot pre-fill a match.
    out.push({
      why: 'display id comes from the job',
      displayFromJob: confirm.jobDisplayId({ job_id: 'Demo_Job-42', input_path: 'C:/x/other.mp4' }),
      displayFallsBackToBasename: confirm.jobDisplayId({ input_path: 'C:/x/other.mp4' }),
      displayEmpty: confirm.jobDisplayId(null),
    });

    console.log(JSON.stringify(out));
    """
)


def run_match_cases() -> list[dict]:
    """Execute the shipped comparison under Node for every (typed, expected) pair."""
    cases = [{"typed": t, "expected": e, "why": why} for (t, e, _ok, why) in MATCH_CASES]
    return _run_node(MATCH_HARNESS, str(CONFIRM_JS), _write_payload(cases))


@requires_node
def test_confirm_rule_is_served_by_the_app() -> None:
    """The rule must live where the app serves it, not in a parallel copy."""
    assert CONFIRM_JS.is_file(), f"{CONFIRM_JS} is missing"
    assert '<script src="/static/studio_delete_confirm.js"></script>' in (
        REPO / "app" / "studio" / "static" / "index.html"
    ).read_text(encoding="utf-8"), "index.html does not load the confirm rule"


@requires_node
@pytest.mark.parametrize(
    ("typed", "expected", "should_match", "why"),
    MATCH_CASES,
    ids=[f"{i:02d}-{why.replace(' ', '-')}" for i, (_t, _e, _ok, why) in enumerate(MATCH_CASES)],
)
def test_only_an_exact_match_is_accepted(typed, expected, should_match, why) -> None:
    """Empty, partial, mismatched and near-miss strings must all be refused."""
    results = run_match_cases()
    case = next(r for r in results if r.get("why") == why)
    assert case["matches"] is should_match, f"{why}: deleteConfirmMatches returned the wrong verdict"
    assert case["canCommit"] is should_match, f"{why}: canCommitDelete returned the wrong verdict"


@requires_node
def test_every_mismatching_case_also_refuses_to_commit() -> None:
    """canCommitDelete and deleteConfirmMatches must never disagree."""
    results = [r for r in run_match_cases() if "why" in r and r["why"] != "display id comes from the job"]
    for case in results:
        assert case["matches"] == case["canCommit"], f"gate disagreement on: {case['why']}"


@requires_node
def test_required_identifier_comes_from_the_job_not_the_page() -> None:
    results = run_match_cases()
    display = next(r for r in results if r.get("why") == "display id comes from the job")
    assert display["displayFromJob"] == JOB_ID
    assert display["displayFallsBackToBasename"] == "other.mp4"
    assert display["displayEmpty"] == ""


@requires_node
def test_no_case_folding_or_trimming_anywhere_in_the_rule() -> None:
    """Guard against a future "helpful" normalisation sneaking into the rule."""
    source = CONFIRM_JS.read_text(encoding="utf-8")
    for forbidden in (".toLowerCase()", ".toUpperCase()", ".trim()"):
        assert forbidden not in source, f"{forbidden} appears in the delete confirm rule; the match must stay exact"


@requires_node
def test_delete_url_carries_the_confirmation() -> None:
    """The client must send what the server now demands, not just check it locally.

    The UI gate protects the person; the `confirm` parameter is what makes the
    request legal at the endpoint. If the client stopped sending it, every
    delete would fail closed with a 400 — the user would type the job name and
    the server would refuse, with nothing in between to explain why.
    """
    harness = textwrap.dedent(
        r"""
        const confirm = require(process.argv[2]);
        const jobId = 'Demo_Job-42';
        const typed = 'Demo_Job-42';
        console.log(JSON.stringify({
          param: confirm.CONFIRM_PARAM,
          url: confirm.deleteUrl(jobId, typed),
          alias: confirm.deleteUrl(jobId, typed, 'delete'),
          // A space and a plus must survive the round trip unambiguously.
          spaced: confirm.deleteUrl('a b', 'a b'),
          plus: confirm.deleteUrl('a+b', 'a+b'),
        }));
        """
    )
    # Payload is a dummy: the harness reads no cases, but _run_node always
    # appends the payload path, and keeping one calling convention avoids the
    # argv-offset difference between `node -e` and `node script.js`.
    out = _run_node(harness, str(CONFIRM_JS), _write_payload({}))

    assert out["param"] == "confirm"
    assert out["url"] == "/api/jobs/Demo_Job-42?confirm=Demo_Job-42"
    # The alias must put the confirmation on the query string, never after it.
    assert out["alias"] == "/api/jobs/Demo_Job-42/delete?confirm=Demo_Job-42"
    # A space is %20 and a plus is %2B, matching the server's `unquote` read.
    assert out["spaced"] == "/api/jobs/a%20b?confirm=a%20b"
    assert out["plus"] == "/api/jobs/a%2Bb?confirm=a%2Bb"


def test_studio_js_sends_the_confirmation_on_both_routes() -> None:
    """Both the DELETE and the POST fallback must go through deleteUrl()."""
    source = STUDIO_JS.read_text(encoding="utf-8")
    assert "const url = deleteUrl(jobId, confirmation);" in source, "the delete request does not build a confirmed URL"
    assert 'deleteUrl(jobId, confirmation, "delete")' in source, "the POST fallback does not carry the confirmation"
    assert "?confirm=${" not in source, "a confirmation is appended by hand somewhere; route it through deleteUrl()"


def test_studio_js_delegates_to_the_shared_rule() -> None:
    """studio.js must not carry a second, divergent implementation."""
    source = STUDIO_JS.read_text(encoding="utf-8")
    assert "window.studioDeleteConfirm" in source, "studio.js does not delegate to the shared rule"
    assert "await deleteJob(job.job_id, confirmation)" in source, (
        "the delete action does not forward the typed confirmation to deleteJob()"
    )
    assert "if (!deleteConfirmMatches(confirmation, jobId))" in source, (
        "deleteJob() does not independently re-verify the confirmation string"
    )
    # A single definition of the comparison, in the served file only.
    assert "function deleteConfirmMatches" not in source, (
        "studio.js re-declares deleteConfirmMatches; there must be one implementation"
    )


WIRING_HARNESS = textwrap.dedent(
    r"""
    // Exercise deleteJob() in isolation: does it issue the request when the
    // confirmation string is empty, partial or mismatched?
    const fs = require('fs');
    const src = fs.readFileSync(process.argv[2], 'utf8');
    const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
    // The real rule file, so the URL under test is the one that ships.
    const rule = require(process.argv[4]);
    const jobId = 'Demo_Job-42';

    // Extract just deleteJob's body from the real source, so the test cannot
    // drift from what ships. Everything it calls is stubbed.
    const start = src.indexOf('async function deleteJob(');
    const end = src.indexOf('\nasync function', start + 10);
    const body = src.slice(start, end);

    const issued = [];
    const toasts = [];
    const out = {};

    const deleteConfirmMatches = rule.deleteConfirmMatches;

    const sandbox = {
      deleteConfirmMatches,
      deleteUrl: rule.deleteUrl,
      activeJobId: null,
      resetJobView: function () { out.resetCalled = true; },
      console: { error: function () { out.errored = true; } },
      toast: function (m) { toasts.push(m); },
      fetch: function (url, opts) { issued.push((opts && opts.method) + ' ' + url); return Promise.resolve({ ok: true, json: async () => ({}) }); },
      setView: function () {},
      loadJobList: async function () {},
      encodeURIComponent: encodeURIComponent,
    };

    const factory = new Function(
      ...Object.keys(sandbox),
      'return (' + body.replace(/^async function deleteJob/, 'async function') + ')'
    );
    const deleteJob = factory(...Object.values(sandbox));

    (async () => {
      for (const c of cases) {
        issued.length = 0;
        toasts.length = 0;
        await deleteJob(jobId, c.confirmation);
        out[c.why] = { issued: issued.slice(), toasts: toasts.slice() };
      }
      console.log(JSON.stringify(out));
    })();
    """
)


@requires_node
def test_delete_request_is_never_issued_for_a_wrong_confirmation() -> None:
    """deleteJob() itself must refuse, independently of the button's state."""
    cases = [
        {"why": "empty", "confirmation": ""},
        {"why": "whitespace", "confirmation": "  "},
        {"why": "partial", "confirmation": "Demo"},
        {"why": "case-shifted", "confirmation": "demo_job-42"},
        {"why": "trailing-space", "confirmation": "Demo_Job-42 "},
        {"why": "wrong-id", "confirmation": "Demo_Job-43"},
        {"why": "undefined", "confirmation": None},
    ]
    results = _run_node(WIRING_HARNESS, str(STUDIO_JS), _write_payload(cases), str(CONFIRM_JS))

    for why in ("empty", "whitespace", "partial", "case-shifted", "trailing-space", "wrong-id", "undefined"):
        case = results[why]
        assert case["issued"] == [], f"delete request was issued for a {why} confirmation: {case['issued']}"
        assert case["toasts"], f"a {why} confirmation produced no user-visible refusal"

    # The exact match is the only string that reaches the network, and it must
    # arrive carrying the confirmation the server now requires.
    exact = _run_node(
        WIRING_HARNESS,
        str(STUDIO_JS),
        _write_payload([{"why": "exact", "confirmation": JOB_ID}]),
        str(CONFIRM_JS),
    )["exact"]
    assert exact["issued"] == [f"DELETE /api/jobs/{JOB_ID}?confirm={JOB_ID}"], (
        f"an exact confirmation should issue exactly one confirmed DELETE, got {exact['issued']}"
    )
