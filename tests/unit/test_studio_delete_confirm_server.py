"""The delete endpoint refuses to act on an unconfirmed request.

This is the direct regression test for the incident that destroyed a real job:
a script sent `DELETE /api/jobs/<id>` and the endpoint deleted it. Nothing was
wrong with the script's intent parsing — the endpoint simply had no way to tell
a deliberate delete from a mis-aimed one, so it destroyed paid API work and ten
manual QA decisions with no undo and no Recycle Bin.

Every request here goes straight at the HTTP endpoint with `urllib`, with no
browser, no `studio.js` and no `studio_delete_confirm.js` in the loop. That is
deliberate: the client-side gate is already covered elsewhere, and the point of
this file is that the *endpoint* holds the line on its own.

Per the hard rule in AGENTS.md, every deletion below targets a job built in a
throwaway `tmp_path` job directory. No real job is involved.

The three required cases are `test_bare_delete_is_rejected`,
`test_wrong_confirmation_is_rejected` and `test_exact_confirmation_deletes`.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

import pytest

from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication
from app.studio.server import (
    DELETE_CONFIRM_PARAM,
    create_server,
    delete_confirmation_matches,
    raw_query_param,
)

# A mixed-case id with an underscore and a digit. Any accidental case folding,
# trimming or prefix matching shows up here as a wrong verdict rather than a
# silent pass, which is the same reasoning used in the client-side test.
JOB_ID = "Demo_Job-42"


# --------------------------------------------------------------------------
# the rule itself
# --------------------------------------------------------------------------

# (supplied, job_id, should_match, why)
MATCH_CASES = [
    (JOB_ID, JOB_ID, True, "exact match is accepted"),
    ("", JOB_ID, False, "empty string is refused"),
    ("   ", JOB_ID, False, "whitespace-only is refused"),
    ("Demo", JOB_ID, False, "partial prefix is refused"),
    ("Demo_Job-4", JOB_ID, False, "one character short is refused"),
    (JOB_ID + " ", JOB_ID, False, "trailing space is refused (no trimming)"),
    (" " + JOB_ID, JOB_ID, False, "leading space is refused (no trimming)"),
    ("demo_job-42", JOB_ID, False, "case-folded is refused (no case folding)"),
    ("DEMO_JOB-42", JOB_ID, False, "upper-cased is refused"),
    (JOB_ID + "x", JOB_ID, False, "extra trailing character is refused"),
    ("Demo_Job-43", JOB_ID, False, "wrong id is refused"),
    (JOB_ID + "\n", JOB_ID, False, "trailing newline is refused"),
    (None, JOB_ID, False, "absent value is refused, not coerced"),
    (42, JOB_ID, False, "non-string value is refused, not coerced"),
    (JOB_ID, "", False, "nothing to confirm against is refused"),
]


@pytest.mark.parametrize(
    ("supplied", "job_id", "should_match", "why"),
    MATCH_CASES,
    ids=[f"{i:02d}-{why.replace(' ', '-')}" for i, (_s, _j, _m, why) in enumerate(MATCH_CASES)],
)
def test_confirmation_rule_is_strict(supplied, job_id, should_match, why):
    assert delete_confirmation_matches(supplied, job_id) is should_match, why


def test_rule_has_no_normalisation():
    """Guard against a future 'helpful' leniency sneaking into the gate."""
    from app.studio import server as server_mod

    src = Path(server_mod.__file__).read_text(encoding="utf-8")
    body = src[src.index("def delete_confirmation_matches(") :]
    body = body[: body.index("\ndef ", 5)]
    for forbidden in (".strip()", ".lower()", ".casefold()", ".upper()", ".startswith("):
        assert forbidden not in body, f"{forbidden} appears in delete_confirmation_matches(); the match must stay exact"


# --------------------------------------------------------------------------
# query decoding
# --------------------------------------------------------------------------


def test_query_param_is_not_plus_folded():
    """A literal '+' must stay a '+', not become a space.

    `parse_qs` would fold it, which would let `?confirm=a+b` confirm a job id of
    `a b` and, worse, let a job id containing '+' be confirmed by a string the
    caller did not believe it sent. Spaces must be written %20.
    """
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}=a+b", DELETE_CONFIRM_PARAM) == "a+b"
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}=a%20b", DELETE_CONFIRM_PARAM) == "a b"
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}=Demo_Job-42", DELETE_CONFIRM_PARAM) == JOB_ID


def test_absent_and_empty_params_are_distinguished():
    assert raw_query_param("", DELETE_CONFIRM_PARAM) is None
    assert raw_query_param("other=1", DELETE_CONFIRM_PARAM) is None
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}", DELETE_CONFIRM_PARAM) == ""
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}=", DELETE_CONFIRM_PARAM) == ""


def test_query_param_is_percent_decoded():
    assert raw_query_param(f"{DELETE_CONFIRM_PARAM}=Demo%5FJob%2D42", DELETE_CONFIRM_PARAM) == JOB_ID


def test_param_name_matches_the_client():
    """The wire contract is pinned on both sides of the language boundary.

    A silent rename on either side would make every delete fail closed, so the
    constant in the Python server and the one in the served JS must agree.
    """
    js = (Path(__file__).resolve().parents[2] / "app/studio/static/studio_delete_confirm.js").read_text(
        encoding="utf-8"
    )
    found = re.search(r'CONFIRM_PARAM\s*=\s*"([^"]+)"', js)
    assert found, "the client rule file no longer declares CONFIRM_PARAM"
    assert found.group(1) == DELETE_CONFIRM_PARAM, (
        f"client expects {found.group(1)!r} but the server requires {DELETE_CONFIRM_PARAM!r}"
    )


# --------------------------------------------------------------------------
# the endpoint
# --------------------------------------------------------------------------


@pytest.fixture
def studio_server(tmp_path):
    app = StudioApplication(base_dir=tmp_path)
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", app, tmp_path

    server.shutdown()
    server.server_close()
    app.close()


def make_job(base_dir: Path, job_id: str = JOB_ID) -> Path:
    """A minimal but genuine job directory, written through the app's writer."""
    job_dir = base_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    manifest = v2manifest.JobManifest(job_id=job_id, input_path=f"{job_id}.mp4")
    v2manifest.save_manifest(job_dir, manifest)
    # A real artifact, so the job is not merely a manifest on disk.
    with wave.open(str(job_dir / "source.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 800)
    return job_dir


def delete(base_url: str, job_id: str, confirm: str | None, method: str = "DELETE"):
    """Issue a delete request, optionally with a confirmation value.

    The job id is placed in the path verbatim: the handler splits `parsed.path`
    and never percent-decodes it, so encoding it here would make the server look
    up a differently-spelled directory. (That is pre-existing and orthogonal to
    the confirmation gate; `JOB_ID` needs no encoding either way.) The
    confirmation, by contrast, is properly encoded — it *is* decoded, and that
    decoding is what these tests are about.
    """
    url = f"{base_url}/api/jobs/{job_id}"
    if method == "POST":
        url += "/delete"
    if confirm is not None:
        url += f"?{DELETE_CONFIRM_PARAM}={urllib.parse.quote(confirm, safe='')}"
    return urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)


def test_bare_delete_is_rejected(studio_server):
    """THE INCIDENT CASE. No confirmation at all: the job must survive."""
    base_url, _, tmp_path = studio_server
    job_dir = make_job(tmp_path)

    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(delete(base_url, JOB_ID, None))

    assert exc.value.code == 400
    body = json.loads(exc.value.read().decode("utf-8"))
    assert body["code"] == "delete_confirmation_required"
    assert DELETE_CONFIRM_PARAM in body["error"]
    assert body["expected"] == JOB_ID
    # The message must say how to proceed, not just refuse.
    assert "confirm=" in body["error"]
    assert job_dir.exists(), "the job was destroyed by an unconfirmed delete"


def test_wrong_confirmation_is_rejected(studio_server):
    """Wrong, partial, case-shifted and padded values are all refused."""
    base_url, _, tmp_path = studio_server
    job_dir = make_job(tmp_path)

    for bad in (
        "",
        "   ",
        "Demo",
        "Demo_Job-4",
        JOB_ID + " ",
        " " + JOB_ID,
        "demo_job-42",
        "DEMO_JOB-42",
        "Demo_Job-43",
        JOB_ID + "x",
    ):
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(delete(base_url, JOB_ID, bad))

        assert exc.value.code == 400, f"{bad!r} should have been refused"
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body["code"] in (
            "delete_confirmation_mismatch",
            "delete_confirmation_required",
        ), f"unexpected error code for {bad!r}: {body['code']}"
        assert job_dir.exists(), f"the job was destroyed by confirmation {bad!r}"


def test_exact_confirmation_deletes(studio_server):
    """The exact job id is the only value that reaches delete_job()."""
    base_url, _, tmp_path = studio_server
    job_dir = make_job(tmp_path)

    with urllib.request.urlopen(delete(base_url, JOB_ID, JOB_ID)) as resp:
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
        assert body["deleted"] is True
        assert body["job_id"] == JOB_ID

    assert not job_dir.exists()


def test_plus_is_a_literal_not_a_space_through_the_endpoint(studio_server):
    """`?confirm=a+b` must arrive as `a+b`, so it cannot confirm a job id `a b`.

    Under `parse_qs` the "+" would be folded to a space and would match. The
    job directory is created under the literal name the server will see, so
    this exercises the decode path the delete route actually uses.

    (A job id needing percent-encoding does not round-trip through the *path* —
    the handler never decodes path segments — but that is pre-existing and
    orthogonal to the confirmation gate.)
    """
    base_url, _, tmp_path = studio_server
    job_dir = make_job(tmp_path, "a+b")

    # "+" stayed literal, so this did NOT match the id "a b" and was refused.
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(delete(base_url, "a+b", "a b"))
    assert exc.value.code == 400
    assert json.loads(exc.value.read().decode("utf-8"))["code"] == "delete_confirmation_mismatch"
    assert job_dir.exists()

    # The literal form is accepted.
    with urllib.request.urlopen(delete(base_url, "a+b", "a+b")) as resp:
        assert resp.status == 200
    assert not job_dir.exists()


def test_post_alias_is_gated_too(studio_server):
    """`POST .../delete` is the same irreversible act and must not be a bypass."""
    base_url, _, tmp_path = studio_server
    job_dir = make_job(tmp_path)

    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(delete(base_url, JOB_ID, None, method="POST"))
    assert exc.value.code == 400
    assert json.loads(exc.value.read().decode("utf-8"))["code"] == "delete_confirmation_required"
    assert job_dir.exists(), "the POST alias deleted an unconfirmed job"

    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(delete(base_url, JOB_ID, "wrong", method="POST"))
    assert exc.value.code == 400
    assert job_dir.exists()

    with urllib.request.urlopen(delete(base_url, JOB_ID, JOB_ID, method="POST")) as resp:
        assert resp.status == 200
    assert not job_dir.exists()


def test_unconfirmed_request_cannot_probe_for_existence(studio_server):
    """Confirmation is checked before the job is looked up.

    Without this ordering, a caller could distinguish 'no such job' from 'you
    forgot the confirmation' and enumerate what exists.
    """
    base_url, _, tmp_path = studio_server
    make_job(tmp_path, "exists_a")
    make_job(tmp_path, "exists_b")

    codes = {}
    for job_id in ("exists_a", "exists_b", "no_such_job"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(delete(base_url, job_id, None))
        codes[job_id] = exc.value.code
        exc.value.read()

    assert set(codes.values()) == {400}, f"unconfirmed calls disclosed existence: {codes}"


def test_cancel_needs_no_confirmation(studio_server):
    """Cancel is recoverable, so it must stay frictionless (explicitly required)."""
    base_url, _, tmp_path = studio_server
    make_job(tmp_path)

    request = urllib.request.Request(
        f"{base_url}/api/jobs/{urllib.parse.quote(JOB_ID)}/cancel", method="POST", data=b"{}"
    )
    with urllib.request.urlopen(request) as resp:
        assert resp.status == 200
        assert json.loads(resp.read().decode("utf-8"))["cancelled"] is True

    # The job is still there: cancel never deletes.
    assert (tmp_path / "jobs" / JOB_ID).exists()


def test_confirmed_delete_of_missing_job_still_reports_404(studio_server):
    """The gate must not swallow the not-found case."""
    base_url, _, _ = studio_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(delete(base_url, "no_such_job", "no_such_job"))
    assert exc.value.code == 404


def test_delete_job_api_is_ungated(studio_server):
    """The gate is at the endpoint, not in delete_job().

    Direct Python callers (tests, tooling, the CLI) keep working; only the HTTP
    surface demands confirmation. Documented rather than accidental.
    """
    _base_url, app, tmp_path = studio_server
    make_job(tmp_path)
    app.delete_job(JOB_ID)
    assert not (tmp_path / "jobs" / JOB_ID).exists()
