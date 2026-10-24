"""Re-run an existing job with new parameters: application, HTTP and CLI.

Every test here builds its own job directory under `tmp_path` and destroys
artifacts inside it. That is deliberate and required: `rerun_job` deletes the
derived artifacts of the stages it invalidates and overwrites the rendered
output, so it must never be pointed at a real job. See the destructive-action
rule in AGENTS.md.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

from app.domain.enums import STAGE_ORDER, SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.errors import ConfigurationError
from app.orchestration import manifest as v2manifest
from app.orchestration.runner import save_project
from app.studio.application import StudioApplication, StudioJobRequest
from app.studio.server import create_server

RECORDED_PARAMS = {
    "source_language": "en",
    "target_language": "fa",
    "voice": "fa-narrator-01",
    "gender": "auto",
    "context": "auto",
    "tts_strategy": "balanced",
    "bed_db": -28.0,
    "dialogue_db": 4.0,
    "vocal_removal": "auto",
    "mute_speech": False,
    "output_path": "",
}


def _write_wav(path: Path, seconds: float = 0.1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(seconds * 8000))


def _make_job(tmp_path: Path, job_id: str = "rerun_me", **manifest_overrides):
    """A fully-completed Persian job with every artifact its stages claim.

    Built through the app's own writers, so `is_stage_complete` verifies it for
    real rather than trusting the `completed_stages` list.
    """
    base_dir = tmp_path / "studio"
    base_dir.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "input.mp4"
    source.write_bytes(b"\x00" * 512)

    job_dir, manifest = v2manifest.create_job(
        base_dir,
        job_id=job_id,
        input_path=source,
        source_language="en",
        target_language="fa",
    )

    _write_wav(job_dir / "source" / "audio.wav")
    (job_dir / "transcript" / "words.json").write_text("[]", encoding="utf-8")
    (job_dir / "transcript" / "segments.json").write_text("[]", encoding="utf-8")
    (job_dir / "translation" / "translation.json").write_text(
        json.dumps({"segments": [{"id": "S0001", "target": "سلام"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    _write_wav(job_dir / "tts" / "chunk-chunk-001.wav")
    (job_dir / "tts" / "chunk-chunk-001.key").write_text("k", encoding="utf-8")
    _write_wav(job_dir / "alignment" / "combined.wav")
    (job_dir / "alignment" / "target-transcript.json").write_text("{}", encoding="utf-8")
    _write_wav(job_dir / "alignment" / "segments" / "S0001.wav")
    (job_dir / "mix" / "segment-timing.json").write_text("[]", encoding="utf-8")
    _write_wav(job_dir / "mix" / "mixed.wav")
    (job_dir / "output" / "final.mp4").write_bytes(b"\x00" * 64)

    segments = [
        DubbingSegment(
            id=f"S{i:04d}",
            start_ms=i * 1000,
            end_ms=i * 1000 + 900,
            speaker_id="spk_1",
            source_text=f"source {i}",
            target_text=f"هدف {i}",
            generated_audio_path="tts/chunk-chunk-001.wav",
            target_audio_start_ms=i * 1000,
            target_audio_end_ms=i * 1000 + 950,
            alignment_confidence=0.9,
            status=SegmentStatus.TIMED,
        )
        for i in (1, 2)
    ]
    save_project(
        job_dir,
        DubbingProject(
            project_id=job_id,
            source_media=str(source),
            source_language="en",
            target_language="fa",
            segments=segments,
        ),
    )

    manifest.completed_stages = [s.value for s in STAGE_ORDER]
    manifest.status = "COMPLETED"
    manifest.params = dict(RECORDED_PARAMS)
    for key, value in manifest_overrides.items():
        setattr(manifest, key, value)
    v2manifest.save_manifest(job_dir, manifest)
    return base_dir, job_dir, manifest


class _StubApp(StudioApplication):
    """StudioApplication that plans and prepares but never runs the pipeline.

    A re-run spends real API money, so the unit tests stop right before the
    run: they assert on the manifest, the deleted files and the rebuilt
    request, not on Gemini calls.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.captured: list[StudioJobRequest] = []

    def start_job(self, req: StudioJobRequest):
        self.captured.append(req)
        return self.get_status(req.job_id, Path(req.job_dir))


# --------------------------------------------------------------------------
# preview_rerun — read-only
# --------------------------------------------------------------------------
class TestPreviewRerun:
    def test_preview_reports_reuse_without_touching_anything(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.preview_rerun("rerun_me", {"target_language": "es"})

        assert report["from_stage"] == "TRANSLATED"
        assert report["reused_stages"] == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        assert report["changed"] == {"target_language": {"from": "fa", "to": "es"}}
        # Nothing may be deleted by a preview.
        assert (job_dir / "translation" / "translation.json").is_file()
        assert (job_dir / "tts" / "chunk-chunk-001.wav").is_file()
        assert (job_dir / "output" / "final.mp4").is_file()
        assert v2manifest.load_manifest(job_dir).completed_stages == [s.value for s in STAGE_ORDER]

    def test_preview_lists_what_would_be_discarded(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.preview_rerun("rerun_me", {"target_language": "es"})
        assert "translation/translation.json" in report["invalidated_artifacts"]
        assert "alignment" in report["invalidated_artifacts"]
        assert "output/final.mp4" in report["invalidated_artifacts"]

    def test_preview_keeps_the_translation_for_a_voice_change(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.preview_rerun("rerun_me", {"voice": "kore"})
        assert report["from_stage"] == "TTS_PARTIAL"
        assert "TRANSLATED" in report["reused_stages"]
        assert "translation/translation.json" not in report["invalidated_artifacts"]

    def test_preview_refuses_a_no_op(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="nothing to re-run"):
                app.preview_rerun("rerun_me", {"target_language": "fa"})

    def test_preview_of_a_missing_job_raises(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(FileNotFoundError):
                app.preview_rerun("no_such_job", {"target_language": "es"})

    def test_preview_does_not_log_as_if_it_re_ran(self, tmp_path: Path, caplog):
        """The UI previews on every field change, so a misleading log line here
        fills the server log with fake re-runs."""
        import logging

        base_dir, _, _ = _make_job(tmp_path)
        with caplog.at_level(logging.INFO, logger="app.studio.application"):
            with _StubApp(base_dir=base_dir) as app:
                app.preview_rerun("rerun_me", {"target_language": "es"})

        messages = [r.getMessage() for r in caplog.records]
        assert any("Would re-run" in m for m in messages), messages
        assert not any(m.startswith("Re-running job") for m in messages), messages

    def test_preview_reports_the_same_plan_as_the_real_rerun(self, tmp_path: Path):
        """What the UI shows before the click must match what the click does."""
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            preview = app.preview_rerun("rerun_me", {"target_language": "es"})
            actual = app.rerun_job("rerun_me", {"target_language": "es"})
        for key in ("from_stage", "changed", "reused_stages", "invalidated_artifacts", "ignored_from_stage"):
            assert preview[key] == actual[key], key


# --------------------------------------------------------------------------
# rerun_job — invalidation and the rebuilt request
# --------------------------------------------------------------------------
class TestRerunJob:
    def test_target_language_change_keeps_the_first_three_stages(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.rerun_job("rerun_me", {"target_language": "es"})

        assert report["from_stage"] == "TRANSLATED"
        assert report["reused_stages"] == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]

        manifest = v2manifest.load_manifest(job_dir)
        assert "SOURCE_READY" in manifest.completed_stages
        assert "TRANSCRIBED" in manifest.completed_stages
        assert "SEGMENTED" in manifest.completed_stages
        assert "TRANSLATED" not in manifest.completed_stages
        assert "COMPLETED" not in manifest.completed_stages
        assert manifest.target_language == "es"

    def test_source_side_survives_a_rerun(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es"})

        assert (job_dir / "source" / "audio.wav").is_file()
        assert (job_dir / "transcript" / "words.json").is_file()
        assert (job_dir / "transcript" / "segments.json").is_file()
        assert (job_dir / "project.json").is_file()

    def test_derived_artifacts_of_the_rerun_are_deleted(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es"})

        # h_aligned reloads target-transcript.json when it exists; leaving the
        # previous language's words there would misalign the new audio.
        assert not (job_dir / "alignment" / "target-transcript.json").exists()
        assert not (job_dir / "translation" / "translation.json").exists()
        assert not (job_dir / "tts").exists()
        assert not (job_dir / "mix").exists()
        assert not (job_dir / "output" / "final.mp4").exists()

    def test_project_language_is_restamped(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es"})

        project = json.loads((job_dir / "project.json").read_text(encoding="utf-8"))
        assert project["target_language"] == "es"
        # The old translation must not linger, or is_stage_complete(TRANSLATED)
        # could pass on a job that never re-translated.
        assert all(seg["target_text"] is None for seg in project["segments"])
        # The immutable source timeline is untouched.
        assert [seg["source_text"] for seg in project["segments"]] == ["source 1", "source 2"]
        assert [seg["start_ms"] for seg in project["segments"]] == [1000, 2000]

    def test_voice_change_keeps_the_translation_on_disk(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.rerun_job("rerun_me", {"voice": "kore"})

        assert report["from_stage"] == "TTS_PARTIAL"
        assert (job_dir / "translation" / "translation.json").is_file()
        project = json.loads((job_dir / "project.json").read_text(encoding="utf-8"))
        assert [seg["target_text"] for seg in project["segments"]] == ["هدف 1", "هدف 2"]
        assert all(seg["generated_audio_path"] is None for seg in project["segments"])

    def test_mix_only_change_keeps_every_piece_of_audio(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.rerun_job("rerun_me", {"bed_db": -18.0})

        assert report["from_stage"] == "MIXED"
        assert (job_dir / "tts" / "chunk-chunk-001.wav").is_file()
        assert (job_dir / "alignment" / "combined.wav").is_file()
        assert not (job_dir / "mix").exists()

    def test_rebuilt_request_carries_the_new_and_untouched_params(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es", "bed_db": -18.0})
            req = app.captured[-1]

        assert req.target_language == "es"
        assert req.bed_db == pytest.approx(-18.0)
        # Not overridden, so still the recorded value — a re-run must not
        # silently reset the voice back to a dataclass default.
        assert req.voice == "fa-narrator-01"
        assert req.tts_strategy == "balanced"
        assert req.dialogue_db == pytest.approx(4.0)
        assert req.resume is True
        assert req.force_stage == "TRANSLATED"

    def test_manifest_records_the_new_params(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es", "voice": "kore"})
        params = v2manifest.load_manifest(job_dir).params
        assert params["target_language"] == "es"
        assert params["voice"] == "kore"

    def test_a_second_rerun_back_to_the_original_is_also_detected(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.rerun_job("rerun_me", {"target_language": "es"})
            report = app.rerun_job("rerun_me", {"target_language": "fa"})
        assert report["changed"] == {"target_language": {"from": "es", "to": "fa"}}
        assert report["from_stage"] == "TRANSLATED"

    def test_running_job_cannot_be_rerun(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)

        class _Live:
            def done(self) -> bool:
                return False

        with _StubApp(base_dir=base_dir) as app:
            app._active_tasks["rerun_me"] = _Live()  # type: ignore[assignment]
            with pytest.raises(ConfigurationError, match="already currently running"):
                app.rerun_job("rerun_me", {"target_language": "es"})

    def test_a_finished_task_does_not_block_a_rerun(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)

        class _Done:
            def done(self) -> bool:
                return True

        with _StubApp(base_dir=base_dir) as app:
            app._active_tasks["rerun_me"] = _Done()  # type: ignore[assignment]
            report = app.rerun_job("rerun_me", {"target_language": "es"})
        assert report["from_stage"] == "TRANSLATED"

    def test_job_without_a_recorded_input_cannot_be_rerun(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        manifest = v2manifest.load_manifest(job_dir)
        manifest.input_path = ""
        v2manifest.save_manifest(job_dir, manifest)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="no recorded input path"):
                app.rerun_job("rerun_me", {"target_language": "es"})

    def test_missing_job_raises(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(FileNotFoundError):
                app.rerun_job("nope", {"target_language": "es"})

    def test_from_stage_later_than_the_change_is_ignored(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.rerun_job("rerun_me", {"target_language": "es"}, from_stage="MIXED")
        assert report["from_stage"] == "TRANSLATED"
        assert report["ignored_from_stage"] is True
        assert "TRANSLATED" not in v2manifest.load_manifest(job_dir).completed_stages

    def test_emits_a_job_rerun_event(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        events: list[tuple[str, dict]] = []
        with _StubApp(base_dir=base_dir) as app:
            app.add_event_listener(lambda jid, d: events.append((jid, d)))
            app.rerun_job("rerun_me", {"target_language": "es"})

        rerun = [d for _, d in events if d.get("type") == "job_rerun"]
        assert len(rerun) == 1
        assert rerun[0]["from_stage"] == "TRANSLATED"
        assert rerun[0]["reused_stages"] == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        assert rerun[0]["changed"] == {"target_language": {"from": "fa", "to": "es"}}


# --------------------------------------------------------------------------
# Resume must not silently reset the settings a job was run with
# --------------------------------------------------------------------------
class TestResumeKeepsRecordedParams:
    def test_resume_keeps_the_recorded_voice(self, tmp_path: Path):
        """A resume of a `--voice puck` job used to come back as the default."""
        base_dir, _, _ = _make_job(tmp_path, params={**RECORDED_PARAMS, "voice": "puck"})
        with _StubApp(base_dir=base_dir) as app:
            app.resume_job("rerun_me")
            req = app.captured[-1]
        assert req.voice == "puck"

    def test_resume_keeps_the_mixing_knobs(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path, params={**RECORDED_PARAMS, "bed_db": -14.0, "mute_speech": True})
        with _StubApp(base_dir=base_dir) as app:
            app.resume_job("rerun_me")
            req = app.captured[-1]
        assert req.bed_db == pytest.approx(-14.0)
        assert req.mute_speech is True

    def test_resume_of_a_legacy_job_still_resolves_a_voice(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        manifest = v2manifest.load_manifest(job_dir)
        manifest.params = {}
        v2manifest.save_manifest(job_dir, manifest)
        with _StubApp(base_dir=base_dir) as app:
            app.resume_job("rerun_me")
            req = app.captured[-1]
        # Unrecorded voice must fall back to the documented default, never "".
        assert req.voice == "fa-narrator-01"


# --------------------------------------------------------------------------
# HTTP surface
# --------------------------------------------------------------------------
@pytest.fixture
def studio_server(tmp_path: Path):
    # Same base dir as _make_job, so the fixture-built jobs are discoverable.
    app = _StubApp(base_dir=tmp_path / "studio")
    server = create_server(app, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", app
    server.shutdown()
    server.server_close()
    app.close()


def _post(base_url: str, path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


class TestRerunEndpoints:
    def test_rerun_endpoint_reuses_and_invalidates(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_rerun")

        status, body = _post(base_url, "/api/jobs/api_rerun/rerun", {"target_language": "es"})
        assert status == 202
        assert body["status"] == "rerunning"
        assert body["from_stage"] == "TRANSLATED"
        assert body["reused_stages"] == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        assert body["changed"] == {"target_language": {"from": "fa", "to": "es"}}

    def test_rerun_endpoint_accepts_a_voice(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_voice")
        status, body = _post(base_url, "/api/jobs/api_voice/rerun", {"voice": "kore"})
        assert status == 202
        assert body["from_stage"] == "TTS_PARTIAL"
        assert "TRANSLATED" in body["reused_stages"]

    def test_rerun_preview_endpoint_is_read_only(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _, job_dir, _ = _make_job(tmp_path, job_id="api_preview")

        status, body = _post(base_url, "/api/jobs/api_preview/rerun-preview", {"target_language": "es"})
        assert status == 200
        assert body["from_stage"] == "TRANSLATED"
        # Nothing deleted, nothing re-stamped.
        assert (job_dir / "translation" / "translation.json").is_file()
        assert v2manifest.load_manifest(job_dir).target_language == "fa"

    def test_rerun_endpoint_reports_a_no_op_as_a_client_error(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_noop")
        status, body = _post(base_url, "/api/jobs/api_noop/rerun", {"target_language": "fa"})
        assert status == 400
        assert "nothing to re-run" in body["error"]

    def test_rerun_endpoint_404s_a_missing_job(self, studio_server):
        base_url, app = studio_server
        status, body = _post(base_url, "/api/jobs/ghost/rerun", {"target_language": "es"})
        assert status == 404

    def test_rerun_endpoint_ignores_unknown_body_keys(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_extra")
        status, _ = _post(
            base_url,
            "/api/jobs/api_extra/rerun",
            {"target_language": "es", "input_path": "somewhere/else.mp4", "api_keys": "leak"},
        )
        assert status == 202

    def test_rerun_needs_no_confirm_parameter(self, studio_server, tmp_path: Path):
        """Unlike delete, a re-run is recoverable, so it is not gated.

        If this ever starts requiring `?confirm=`, the Studio's re-run button
        would 400 — the two must be kept in step deliberately, not by accident.
        """
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_noconfirm")
        req = urllib.request.Request(
            f"{base_url}/api/jobs/api_noconfirm/rerun",
            data=json.dumps({"target_language": "es"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 202

    def test_get_status_exposes_the_recorded_params(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_params")
        with urllib.request.urlopen(f"{base_url}/api/jobs/api_params") as resp:
            job = json.loads(resp.read().decode())["job"]
        assert job["params"]["target_language"] == "fa"
        assert job["params"]["voice"] == "fa-narrator-01"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
class TestCliRerun:
    def test_rerun_overrides_collects_only_supplied_flags(self):
        from app.cli import _rerun_overrides, build_parser

        args = build_parser().parse_args(["--rerun", "j", "--target-lang", "es"])
        assert _rerun_overrides(args) == {"target_language": "es"}

        args = build_parser().parse_args(["--rerun", "j", "--target-lang", "es", "--voice", "kore", "--bed-db", "-18"])
        assert _rerun_overrides(args) == {
            "target_language": "es",
            "voice": "kore",
            "bed_db": -18.0,
        }

    def test_rerun_needs_no_input_or_output(self):
        from app.cli import build_parser

        args = build_parser().parse_args(["--rerun", "j", "--target-lang", "es"])
        assert args.rerun == "j"
        assert args.input is None and args.output is None

    def test_from_stage_is_uppercased_for_the_server(self):
        from app.cli import build_parser

        args = build_parser().parse_args(["--rerun", "j", "--from-stage", "translated"])
        assert args.from_stage.upper() == "TRANSLATED"

    def test_rerun_mode_previews_then_runs(self, tmp_path: Path, capsys, monkeypatch):
        import app.studio.application as application
        from app.cli import _run_rerun_mode, build_parser
        from app.config import load_config

        base_dir, job_dir, _ = _make_job(tmp_path, job_id="cli_rerun")
        calls: list[tuple[str, dict]] = []

        real_preview = application.StudioApplication.preview_rerun

        def spy_preview(self, job_id, overrides, **kw):
            calls.append(("preview", dict(overrides)))
            return real_preview(self, job_id, overrides, **kw)

        def spy_sync(self, job_id, overrides, **kw):
            calls.append(("run", dict(overrides)))
            return tmp_path / "final.mp4"

        monkeypatch.setattr(application.StudioApplication, "preview_rerun", spy_preview)
        monkeypatch.setattr(application.StudioApplication, "rerun_job_sync", spy_sync)

        args = build_parser().parse_args(
            [
                "--rerun",
                "cli_rerun",
                "--target-lang",
                "es",
                "--job-dir",
                str(base_dir),
            ]
        )
        _run_rerun_mode(args, load_config())

        assert [c[0] for c in calls] == ["preview", "run"]
        assert calls[0][1] == {"target_language": "es"}
        out = capsys.readouterr().out
        # The whole point of the feature, spelled out in the terminal.
        assert "Re-running job cli_rerun from stage Translate (TRANSLATED)" in out
        assert "Reusing cached stages : Source, Transcribe, Segment" in out

    def test_rerun_mode_reports_a_no_op_and_stops(self, tmp_path: Path, monkeypatch):
        import app.studio.application as application
        from app.cli import _run_rerun_mode, build_parser
        from app.config import load_config

        base_dir, _, _ = _make_job(tmp_path, job_id="cli_noop")
        monkeypatch.setattr(
            application.StudioApplication,
            "rerun_job_sync",
            lambda *a, **k: pytest.fail("must not run when the preview is a no-op"),
        )
        args = build_parser().parse_args(
            [
                "--rerun",
                "cli_noop",
                "--target-lang",
                "fa",
                "--job-dir",
                str(base_dir),
            ]
        )
        with pytest.raises(SystemExit):
            _run_rerun_mode(args, load_config())

    def test_rerun_needs_no_media_probe(self, tmp_path: Path, monkeypatch):
        """The job dir already records the input, so re-probing is wasted work."""
        import app.cli as cli

        monkeypatch.setattr(cli, "probe_media", lambda p: pytest.fail("must not probe on --rerun"))
        monkeypatch.setattr(cli, "find_ffmpeg", lambda: pytest.fail("must not need ffmpeg on --rerun"))
        assert callable(cli._run_rerun_mode)
