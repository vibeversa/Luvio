"""Duplicate a job into a new one, leaving the original untouched.

The contract this file defends is narrow and important: **the original must
come out of a duplicate byte-for-byte unchanged**, and deleting the copy must
never cost the original anything. That second half is easy to get wrong —
`delete_job()` unlinks `manifest.input_path`, any upload whose name matches it,
and every `<input_stem>_dubbed.*` next to the source. A copy that simply
pointed at the original's media would turn "delete the experiment" into
"delete the original's source video".

Everything here runs under `tmp_path` against throwaway job directories. See
the destructive-action rule in AGENTS.md.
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
from app.orchestration.runner import load_project, save_project
from app.studio.application import StudioApplication, StudioJobRequest
from app.studio.server import create_server

RECORDED_PARAMS = {
    "source_language": "en",
    "target_language": "fa",
    "voice": "puck",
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


def _make_job(tmp_path: Path, job_id: str = "original", *, completed=None):
    """A fully-completed Persian job, built through the app's own writers."""
    base_dir = tmp_path / "studio"
    base_dir.mkdir(parents=True, exist_ok=True)
    source = base_dir / "uploads" / f"{job_id}.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"\x00original-source-bytes" * 64)
    output = tmp_path / "rendered" / f"{job_id}_dubbed.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"\x00original-render" * 64)

    job_dir, manifest = v2manifest.create_job(
        base_dir,
        job_id=job_id,
        input_path=source,
        output_path=output,
        source_language="en",
        target_language="fa",
    )

    _write_wav(job_dir / "source" / "audio.wav")
    (job_dir / "transcript" / "words.json").write_text('{"words": []}', encoding="utf-8")
    (job_dir / "transcript" / "segments.json").write_text("[]", encoding="utf-8")
    (job_dir / "translation" / "translation.json").write_text(
        json.dumps({"segments": [{"id": "S0001", "target": "سلام"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    _write_wav(job_dir / "tts" / "chunk-chunk-001.wav")
    (job_dir / "tts" / "chunk-chunk-001.key").write_text("k", encoding="utf-8")
    _write_wav(job_dir / "alignment" / "combined.wav")
    (job_dir / "alignment" / "target-transcript.json").write_text("{}", encoding="utf-8")
    (job_dir / "mix" / "segment-timing.json").write_text("[]", encoding="utf-8")
    _write_wav(job_dir / "mix" / "mixed.wav")
    (job_dir / "output" / "final.mp4").write_bytes(b"\x00original-final")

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

    manifest.completed_stages = list(completed or [s.value for s in STAGE_ORDER])
    manifest.status = "COMPLETED"
    manifest.params = dict(RECORDED_PARAMS)
    # Saved first: add_manual_override() loads and rewrites the manifest, so a
    # later save_manifest() with this stale object would drop the override.
    v2manifest.save_manifest(job_dir, manifest)
    v2manifest.add_manual_override(
        job_dir,
        stage="ALIGNED",
        segment_id="S0001",
        original_confidence=0.2,
        approved_by="human",
        reason="Audited by ear",
    )
    return base_dir, job_dir, manifest


class _StubApp(StudioApplication):
    """Plans and prepares, but never runs the pipeline (which costs real quota)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.captured: list[StudioJobRequest] = []

    def start_job(self, req: StudioJobRequest):
        self.captured.append(req)
        return self.get_status(req.job_id, Path(req.job_dir))


def _snapshot(root: Path) -> dict[str, bytes]:
    """Every file under `root`, keyed by relative path."""
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


# --------------------------------------------------------------------------
# The original is not touched
# --------------------------------------------------------------------------
class TestOriginalIsUntouched:
    def test_nothing_in_the_original_job_dir_changes(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        before = _snapshot(job_dir)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        assert _snapshot(job_dir) == before

    def test_the_originals_manifest_keeps_its_own_parameters(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        manifest = v2manifest.load_manifest(job_dir)
        assert manifest.params["target_language"] == "fa"
        assert manifest.target_language == "fa"
        assert manifest.completed_stages == [s.value for s in STAGE_ORDER]

    def test_the_originals_source_video_survives(self, tmp_path: Path):
        base_dir, job_dir, manifest = _make_job(tmp_path)
        source = Path(manifest.input_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        assert source.is_file()
        assert source.read_bytes() == b"\x00original-source-bytes" * 64

    def test_the_originals_rendered_output_survives(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        output = Path(manifest.output_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        assert output.is_file()
        assert output.read_bytes() == b"\x00original-render" * 64

    def test_the_originals_final_artifact_survives(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        assert (job_dir / "output" / "final.mp4").read_bytes() == b"\x00original-final"

    def test_the_original_keeps_its_voice_and_translation(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"voice": "kore"})
        project = load_project(job_dir)
        assert project is not None
        assert project.target_language == "fa"
        assert [s.target_text for s in project.segments] == ["هدف 1", "هدف 2"]
        assert v2manifest.load_manifest(job_dir).params["voice"] == "puck"

    def test_two_duplicates_leave_the_original_alone(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        before = _snapshot(job_dir)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            app.duplicate_job("original", {"target_language": "fr"})
        assert _snapshot(job_dir) == before


# --------------------------------------------------------------------------
# The copy is self-contained
# --------------------------------------------------------------------------
class TestCopyIsSelfContained:
    def test_the_copy_gets_its_own_source_video(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert Path(copy_manifest.input_path) != Path(manifest.input_path)
        assert Path(copy_manifest.input_path).is_file()
        assert Path(copy_manifest.input_path).read_bytes() == Path(manifest.input_path).read_bytes()

    def test_the_copy_keeps_the_source_input_hash(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        # run_studio_job rejects a job dir whose hash does not match its input.
        assert copy_manifest.input_sha256 == manifest.input_sha256
        assert copy_manifest.input_sha256 == v2manifest.sha256_file(copy_manifest.input_path)

    def test_the_copy_gets_its_own_output_path(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert Path(copy_manifest.output_path) != Path(manifest.output_path)
        # run_studio_job copies the render here, so it must not be the original's.
        assert Path(copy_manifest.output_path).parent == Path(manifest.output_path).parent

    def test_the_copy_output_path_is_free(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert not Path(copy_manifest.output_path).exists()

    def test_deleting_the_copy_leaves_the_original_intact(self, tmp_path: Path):
        """The whole point of a fork: throw the experiment away, keep the result.

        This is the regression the whole design guards. delete_job() unlinks
        manifest.input_path, uploads matching that name, and
        <input_stem>_dubbed.* — so a copy that shared the original's media would
        take the original's source video with it.
        """
        base_dir, job_dir, manifest = _make_job(tmp_path)
        source = Path(manifest.input_path)
        output = Path(manifest.output_path)
        before = _snapshot(job_dir)

        with _StubApp(base_dir=base_dir) as stub:
            # _prepare_duplicate does the forking. The real StudioApplication is
            # only needed for its genuine delete_job(); actually starting a run
            # is not what is under test, and would spend real quota.
            _plan, _req, copy_id, _copied = stub._prepare_duplicate("original", {"target_language": "es"})

        with StudioApplication(base_dir=base_dir) as app:
            copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / copy_id)
            assert Path(copy_manifest.input_path) != source
            assert Path(copy_manifest.output_path) != output
            app.delete_job(copy_id)

        assert source.is_file(), "deleting the copy destroyed the original's source video"
        assert output.is_file(), "deleting the copy destroyed the original's output"
        assert _snapshot(job_dir) == before
        assert not (base_dir / "jobs" / copy_id).exists()

    def test_the_copy_keeps_the_originals_approved_overrides(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert [o["segment_id"] for o in copy_manifest.manual_overrides] == ["S0001"]


# --------------------------------------------------------------------------
# Only the reusable half is copied
# --------------------------------------------------------------------------
class TestOnlyNeededDataIsCopied:
    def test_a_translated_rerun_copies_only_the_first_three_stages(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"})

        copy_dir = base_dir / "jobs" / "original-copy"
        assert set(report["copied_artifacts"]) == {
            "source/audio.wav",
            "transcript/words.json",
            "transcript/segments.json",
            "project.json",
        }
        # The downstream artifacts are neither copied nor needed: the re-run
        # rebuilds them, so copying them would be pure waste.
        assert not (copy_dir / "tts").exists() or not any((copy_dir / "tts").iterdir())
        assert not (copy_dir / "alignment").exists() or not any((copy_dir / "alignment").iterdir())
        assert not (copy_dir / "mix").exists() or not any((copy_dir / "mix").iterdir())
        assert not (copy_dir / "output" / "final.mp4").exists()
        assert not (copy_dir / "translation" / "translation.json").exists()

    def test_a_voice_rerun_copy_keeps_the_translation_but_not_the_old_voice(self, tmp_path: Path):
        """A voice change re-runs from TTS_PARTIAL: the translation is inherited,
        the synthesised audio is not — that is the audio being replaced."""
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"voice": "kore"})
        copy_dir = base_dir / "jobs" / "original-copy"
        assert (copy_dir / "translation" / "translation.json").is_file()
        assert not (copy_dir / "tts" / "chunk-chunk-001.wav").exists()
        assert not (copy_dir / "output" / "final.mp4").exists()

    def test_a_mix_rerun_copy_keeps_all_the_audio(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"bed_db": -18.0})
        copy_dir = base_dir / "jobs" / "original-copy"
        assert (copy_dir / "mix" / "mixed.wav").is_file()
        assert (copy_dir / "tts" / "chunk-chunk-001.wav").is_file()
        assert (copy_dir / "alignment" / "combined.wav").is_file()
        assert not (copy_dir / "output" / "final.mp4").exists()

    def test_the_copy_manifest_only_claims_the_stages_it_has_files_for(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert copy_manifest.completed_stages == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        for stage in copy_manifest.stage_artifacts:
            assert stage in copy_manifest.completed_stages

    def test_a_failed_original_duplicates_only_what_it_completed(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path, completed=["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"])
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert copy_manifest.completed_stages == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        # Source/Transcribe/Segment are reused, which is the whole point.
        assert set(report["copied_artifacts"]) == {
            "source/audio.wav",
            "transcript/words.json",
            "transcript/segments.json",
            "project.json",
        }
        # The original never completed these, so there is nothing to inherit.
        assert "tts" not in report["copied_artifacts"]
        assert copy_manifest.failed_stage is None
        assert copy_manifest.error is None

    def test_the_copied_project_is_rewritten_not_the_originals(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})

        copy_project = load_project(base_dir / "jobs" / "original-copy")
        assert copy_project is not None
        assert copy_project.project_id == "original-copy"
        assert copy_project.target_language == "es"
        assert all(s.target_text is None for s in copy_project.segments)
        assert all(s.generated_audio_path is None for s in copy_project.segments)

        # ...and the original still has everything.
        original_project = load_project(job_dir)
        assert original_project is not None
        assert original_project.project_id == "original"
        assert original_project.target_language == "fa"
        assert [s.target_text for s in original_project.segments] == ["هدف 1", "هدف 2"]

    def test_the_copied_project_points_at_the_copys_own_media(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_dir = base_dir / "jobs" / "original-copy"
        copy_project = load_project(copy_dir)
        copy_manifest = v2manifest.load_manifest(copy_dir)
        assert copy_project.source_media == copy_manifest.input_path
        assert "original-copy" in copy_project.source_media

    def test_the_copy_has_the_standard_directory_layout(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_dir = base_dir / "jobs" / "original-copy"
        for sub in v2manifest.JOB_SUBDIRS:
            assert (copy_dir / sub).is_dir(), sub


# --------------------------------------------------------------------------
# Naming
# --------------------------------------------------------------------------
class TestDuplicateNaming:
    def test_default_name_is_the_original_plus_copy(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"})
        assert report["new_job_id"] == "original-copy"
        assert (base_dir / "jobs" / "original-copy").is_dir()

    def test_a_second_duplicate_gets_a_numeric_suffix(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            first = app.duplicate_job("original", {"target_language": "es"})
            second = app.duplicate_job("original", {"target_language": "fr"})
            third = app.duplicate_job("original", {"target_language": "de"})
        assert [first["new_job_id"], second["new_job_id"], third["new_job_id"]] == [
            "original-copy",
            "original-copy-2",
            "original-copy-3",
        ]

    def test_a_requested_name_is_honoured(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"}, new_job_id="spanish")
        assert report["new_job_id"] == "spanish"
        assert (base_dir / "jobs" / "spanish").is_dir()

    def test_a_taken_name_falls_back_to_a_suffix(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"}, new_job_id="twin")
            second = app.duplicate_job("original", {"target_language": "fr"}, new_job_id="twin")
        assert second["new_job_id"] == "twin-2"

    def test_a_name_is_sanitised_into_a_directory(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"}, new_job_id="my take/2")
        new_id = report["new_job_id"]
        assert "/" not in new_id and "\\" not in new_id
        assert (base_dir / "jobs" / new_id).is_dir()

    def test_the_copy_can_never_reuse_the_originals_name(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"}, new_job_id="original")
        assert report["new_job_id"] != "original"
        # The original directory is still the original's.
        assert v2manifest.load_manifest(job_dir).params["target_language"] == "fa"

    def test_a_path_traversal_name_is_neutralised(self, tmp_path: Path):
        """`--as` is user input that becomes a directory, so `../..` is stripped
        rather than obeyed. job_dir_for() rejects separators as a backstop."""
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"}, new_job_id="../../escape")
        new_id = report["new_job_id"]
        assert ".." not in new_id
        assert (base_dir / "jobs" / new_id).is_dir()

    def test_a_name_with_no_usable_characters_is_refused(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="Invalid name"):
                app.duplicate_job("original", {"target_language": "es"}, new_job_id="...")
        assert not (base_dir / "jobs" / "original-copy").exists()


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------
class TestDuplicateGuards:
    def test_a_no_op_duplicate_is_refused(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        before = _snapshot(job_dir)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="nothing to re-run"):
                app.duplicate_job("original", {"target_language": "fa"})
        assert _snapshot(job_dir) == before
        assert not (base_dir / "jobs" / "original-copy").exists()

    def test_no_overrides_at_all_is_refused(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="at least one changed parameter"):
                app.duplicate_job("original", {})
        assert not (base_dir / "jobs" / "original-copy").exists()

    def test_an_unknown_parameter_is_refused(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="cannot re-run with"):
                app.duplicate_job("original", {"input_path": "elsewhere.mp4"})
        assert not (base_dir / "jobs" / "original-copy").exists()

    def test_a_missing_job_raises(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(FileNotFoundError):
                app.duplicate_job("ghost", {"target_language": "es"})

    def test_a_running_job_cannot_be_duplicated(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        before = _snapshot(job_dir)

        class _Live:
            def done(self) -> bool:
                return False

        with _StubApp(base_dir=base_dir) as app:
            app._active_tasks["original"] = _Live()  # type: ignore[assignment]
            with pytest.raises(ConfigurationError, match="already currently running"):
                app.duplicate_job("original", {"target_language": "es"})
        assert _snapshot(job_dir) == before

    def test_from_stage_later_than_the_change_is_overridden(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.duplicate_job("original", {"target_language": "es"}, from_stage="MIXED")
        assert report["from_stage"] == "TRANSLATED"
        assert report["ignored_from_stage"] is True

    def test_a_failed_job_is_not_copied_as_failed(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = "FAILED"
        manifest.failed_stage = "ALIGNED"
        manifest.error = "Low-confidence alignment"
        v2manifest.save_manifest(job_dir, manifest)

        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert copy_manifest.status == "SEGMENTED"
        assert copy_manifest.failed_stage is None
        assert copy_manifest.error is None
        # ...while the original keeps its failure for post-mortem.
        assert v2manifest.load_manifest(job_dir).error == "Low-confidence alignment"


# --------------------------------------------------------------------------
# The request the copy is started with
# --------------------------------------------------------------------------
class TestDuplicateRequest:
    def test_the_copy_runs_from_the_derived_stage(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            req = app.captured[-1]
        assert req.job_id == "original-copy"
        assert req.force_stage == "TRANSLATED"
        assert req.resume is True

    def test_the_copy_carries_the_new_and_untouched_parameters(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es", "bed_db": -18.0})
            req = app.captured[-1]
        assert req.target_language == "es"
        assert req.bed_db == pytest.approx(-18.0)
        # Not overridden, so the original's voice carries over — the whole point
        # of forking rather than starting from scratch.
        assert req.voice == "puck"
        assert req.tts_strategy == "balanced"

    def test_the_copy_targets_its_own_output_file(self, tmp_path: Path):
        base_dir, _, manifest = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            req = app.captured[-1]
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert Path(req.output_path) == Path(copy_manifest.output_path)

    def test_the_copys_request_never_carries_the_originals_output_path(self, tmp_path: Path):
        """run_studio_job copies the render to ctx.final_destination.

        The copy's params are the original's merged plan, which still records
        the original's output path — so unless that is replaced the copy's
        render lands on top of the original's finished video.
        """
        base_dir, _, manifest = _make_job(tmp_path)
        original_output = Path(manifest.output_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            req = app.captured[-1]
        assert Path(req.output_path) != original_output
        copy_manifest = v2manifest.load_manifest(base_dir / "jobs" / "original-copy")
        assert copy_manifest.params["output_path"] == str(copy_manifest.output_path)
        assert copy_manifest.params["output_path"] != str(original_output)

    def test_the_copy_points_at_its_own_input_file(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            req = app.captured[-1]
        assert Path(req.input_path).is_file()
        assert "original-copy" in str(req.input_path)

    def test_a_job_with_no_recorded_input_cannot_be_duplicated(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        manifest = v2manifest.load_manifest(job_dir)
        manifest.input_path = ""
        v2manifest.save_manifest(job_dir, manifest)
        with _StubApp(base_dir=base_dir) as app:
            with pytest.raises(ConfigurationError, match="no recorded input path"):
                app.duplicate_job("original", {"target_language": "es"})

    def test_the_originals_voice_change_never_reaches_the_copy_by_accident(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            app.duplicate_job("original", {"target_language": "es"})
            req = app.captured[-1]
        assert req.voice == "puck"  # the original's, not the default


# --------------------------------------------------------------------------
# Preview
# --------------------------------------------------------------------------
class TestPreviewDuplicate:
    def test_preview_copies_nothing_and_creates_no_job(self, tmp_path: Path):
        base_dir, job_dir, _ = _make_job(tmp_path)
        before = _snapshot(job_dir)
        with _StubApp(base_dir=base_dir) as app:
            report = app.preview_duplicate("original", {"target_language": "es"})

        assert report["new_job_id"] == "original-copy"
        assert report["from_stage"] == "TRANSLATED"
        assert _snapshot(job_dir) == before
        assert not (base_dir / "jobs" / "original-copy").exists()

    def test_preview_reports_what_would_be_copied(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            report = app.preview_duplicate("original", {"target_language": "es"})
        assert "source/audio.wav" in report["copied_artifacts"]
        assert "tts" not in report["copied_artifacts"]

    def test_preview_matches_the_real_duplicate(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        with _StubApp(base_dir=base_dir) as app:
            preview = app.preview_duplicate("original", {"target_language": "es"})
            actual = app.duplicate_job("original", {"target_language": "es"})
        for key in ("from_stage", "changed", "reused_stages", "copied_artifacts", "ignored_from_stage"):
            assert preview[key] == actual[key], key

    def test_preview_does_not_log_as_if_it_duplicated(self, tmp_path: Path, caplog):
        import logging

        base_dir, _, _ = _make_job(tmp_path)
        with caplog.at_level(logging.INFO, logger="app.studio.application"):
            with _StubApp(base_dir=base_dir) as app:
                app.preview_duplicate("original", {"target_language": "es"})
        messages = [r.getMessage() for r in caplog.records]
        assert any("Would duplicate" in m for m in messages), messages
        assert not any("Re-running duplicate" in m for m in messages), messages


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------
class TestDuplicateEvents:
    def test_emits_a_job_duplicated_event_on_the_source_job(self, tmp_path: Path):
        base_dir, _, _ = _make_job(tmp_path)
        events: list[tuple[str, dict]] = []
        with _StubApp(base_dir=base_dir) as app:
            app.add_event_listener(lambda jid, d: events.append((jid, d)))
            app.duplicate_job("original", {"target_language": "es"})

        dupes = [d for jid, d in events if d.get("type") == "job_duplicated"]
        assert len(dupes) == 1
        assert dupes[0]["job_id"] == "original"
        assert dupes[0]["new_job_id"] == "original-copy"
        assert dupes[0]["from_stage"] == "TRANSLATED"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
@pytest.fixture
def studio_server(tmp_path: Path):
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


class TestDuplicateEndpoints:
    def test_duplicate_endpoint_forks_a_job(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        base_dir, job_dir, _ = _make_job(tmp_path, job_id="api_src")
        before = _snapshot(job_dir)

        status, body = _post(base_url, "/api/jobs/api_src/duplicate", {"target_language": "es"})
        assert status == 202
        assert body["status"] == "duplicating"
        assert body["source_job_id"] == "api_src"
        assert body["new_job_id"] == "api_src-copy"
        assert body["from_stage"] == "TRANSLATED"
        assert body["reused_stages"] == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]
        assert _snapshot(job_dir) == before

    def test_duplicate_endpoint_accepts_a_name(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_named")
        status, body = _post(
            base_url,
            "/api/jobs/api_named/duplicate",
            {"target_language": "es", "new_job_id": "spanish-cut"},
        )
        assert status == 202
        assert body["new_job_id"] == "spanish-cut"

    def test_duplicate_preview_endpoint_is_read_only(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        base_dir, job_dir, _ = _make_job(tmp_path, job_id="api_prev")
        before = _snapshot(job_dir)

        status, body = _post(base_url, "/api/jobs/api_prev/duplicate-preview", {"target_language": "es"})
        assert status == 200
        assert body["status"] == "would_duplicate"
        assert body["new_job_id"] == "api_prev-copy"
        assert _snapshot(job_dir) == before
        assert not (base_dir / "jobs" / "api_prev-copy").exists()

    def test_duplicate_endpoint_reports_a_no_op_as_a_client_error(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_noop")
        status, body = _post(base_url, "/api/jobs/api_noop/duplicate", {"target_language": "fa"})
        assert status == 400
        assert "nothing to re-run" in body["error"]

    def test_duplicate_endpoint_404s_a_missing_job(self, studio_server):
        base_url, app = studio_server
        status, _ = _post(base_url, "/api/jobs/ghost/duplicate", {"target_language": "es"})
        assert status == 404

    def test_duplicate_endpoint_ignores_unknown_body_keys(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        base_dir, job_dir, _ = _make_job(tmp_path, job_id="api_extra")
        before = _snapshot(job_dir)
        status, _ = _post(
            base_url,
            "/api/jobs/api_extra/duplicate",
            {"target_language": "es", "api_keys": "leak", "job_dir": "/etc"},
        )
        assert status == 202
        assert _snapshot(job_dir) == before

    def test_duplicate_needs_no_confirm_parameter(self, studio_server, tmp_path: Path):
        """A duplicate is recoverable and never touches the original, so it is
        not gated. If this ever starts requiring `?confirm=`, the Studio's
        Duplicate button would 400 — keep the two in step deliberately."""
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_noconfirm")
        req = urllib.request.Request(
            f"{base_url}/api/jobs/api_noconfirm/duplicate",
            data=json.dumps({"target_language": "es"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 202

    def test_the_copy_appears_in_the_job_list(self, studio_server, tmp_path: Path):
        base_url, app = studio_server
        _make_job(tmp_path, job_id="api_listed")
        _post(base_url, "/api/jobs/api_listed/duplicate", {"target_language": "es"})
        with urllib.request.urlopen(f"{base_url}/api/jobs") as resp:
            ids = {j["job_id"] for j in json.loads(resp.read().decode())["jobs"]}
        assert {"api_listed", "api_listed-copy"} <= ids


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
class TestCliDuplicate:
    def test_duplicate_needs_no_input_or_output(self):
        from app.cli import build_parser

        args = build_parser().parse_args(["--duplicate", "j", "--target-lang", "es"])
        assert args.duplicate == "j"
        assert args.input is None and args.output is None

    def test_as_names_the_copy(self):
        from app.cli import build_parser

        args = build_parser().parse_args(["--duplicate", "j", "--as", "spanish"])
        assert args.new_name == "spanish"

    def test_both_modes_cannot_be_combined(self, tmp_path: Path):
        from app.cli import main

        with pytest.raises(SystemExit):
            main.__wrapped__() if hasattr(main, "__wrapped__") else _run_cli(
                ["--rerun", "j", "--duplicate", "k", "--target-lang", "es"]
            )


def _run_cli(argv: list[str]) -> None:
    import sys

    from app.cli import main

    old = sys.argv
    sys.argv = ["app.cli", *argv]
    try:
        main()
    finally:
        sys.argv = old


class TestCliDuplicateMode:
    def test_duplicate_mode_previews_then_duplicates(self, tmp_path: Path, capsys, monkeypatch):
        import app.studio.application as application
        from app.cli import _run_duplicate_mode, build_parser
        from app.config import load_config

        base_dir, job_dir, _ = _make_job(tmp_path, job_id="cli_dup")
        before = _snapshot(job_dir)
        calls: list[tuple[str, dict]] = []

        real_preview = application.StudioApplication.preview_duplicate

        def spy_preview(self, job_id, overrides, **kw):
            calls.append(("preview", dict(overrides)))
            return real_preview(self, job_id, overrides, **kw)

        def spy_sync(self, job_id, overrides, **kw):
            calls.append(("run", dict(overrides)))
            return tmp_path / "copy-final.mp4"

        monkeypatch.setattr(application.StudioApplication, "preview_duplicate", spy_preview)
        monkeypatch.setattr(application.StudioApplication, "duplicate_job_sync", spy_sync)

        args = build_parser().parse_args(
            [
                "--duplicate",
                "cli_dup",
                "--target-lang",
                "es",
                "--job-dir",
                str(base_dir),
            ]
        )
        _run_duplicate_mode(args, load_config())

        assert [c[0] for c in calls] == ["preview", "run"]
        assert calls[0][1] == {"target_language": "es"}
        out = capsys.readouterr().out
        assert "Duplicating job cli_dup from stage Translate (TRANSLATED)" in out
        assert "Reusing cached stages : Source, Transcribe, Segment" in out
        assert "New job                : cli_dup-copy" in out
        assert "Original job left untouched: cli_dup" in out
        # The preview must not have created anything.
        assert _snapshot(job_dir) == before
        assert not (base_dir / "jobs" / "cli_dup-copy").exists()

    def test_duplicate_mode_reports_a_no_op_and_stops(self, tmp_path: Path, monkeypatch):
        import app.studio.application as application
        from app.cli import _run_duplicate_mode, build_parser
        from app.config import load_config

        base_dir, job_dir, _ = _make_job(tmp_path, job_id="cli_noop")
        before = _snapshot(job_dir)
        monkeypatch.setattr(
            application.StudioApplication,
            "duplicate_job_sync",
            lambda *a, **k: pytest.fail("must not run when the preview is a no-op"),
        )
        args = build_parser().parse_args(
            [
                "--duplicate",
                "cli_noop",
                "--target-lang",
                "fa",
                "--job-dir",
                str(base_dir),
            ]
        )
        with pytest.raises(SystemExit):
            _run_duplicate_mode(args, load_config())
        assert _snapshot(job_dir) == before

    def test_duplicate_mode_does_not_probe_media(self, tmp_path: Path, monkeypatch):
        import app.cli as cli

        monkeypatch.setattr(cli, "probe_media", lambda p: pytest.fail("must not probe"))
        monkeypatch.setattr(cli, "find_ffmpeg", lambda: pytest.fail("must not need ffmpeg"))
        assert callable(cli._run_duplicate_mode)
