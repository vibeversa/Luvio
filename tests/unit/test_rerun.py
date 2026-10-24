"""Unit tests for re-running a job with new parameters.

Two things are being defended here, and both are money:

* the *reuse* decision — a target-language change must not re-transcribe, and a
  voice change must not re-translate either;
* the *invalidation* decision — un-marking a stage is not enough, because the
  handlers reuse the files on disk. A re-run that leaves the previous target
  language's `alignment/target-transcript.json` in place aligns the new audio
  against the old language's words and produces a confidently wrong result.

Everything here runs against `tmp_path`. See the destructive-action rule in
AGENTS.md: never point these at a real job directory.
"""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from app.domain.enums import STAGE_ORDER, SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.errors import ConfigurationError
from app.orchestration import manifest as v2manifest
from app.orchestration.rerun import (
    RERUN_PARAM_STAGE,
    invalidate_stage_artifacts,
    manifest_params,
    normalize_param,
    plan_rerun,
    request_params,
    reset_project_derived,
    stage_artifact_paths,
)

RECORDED = {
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
    "output_path": "out/dubbed.mp4",
}


# --------------------------------------------------------------------------
# Which stage each parameter invalidates
# --------------------------------------------------------------------------
class TestParamStageMapping:
    @pytest.mark.parametrize(
        "param,expected",
        [
            ("source_language", "TRANSCRIBED"),
            ("transcribe_model", "TRANSCRIBED"),
            ("context", "SEGMENTED"),
            ("target_language", "TRANSLATED"),
            ("translation_model", "TRANSLATED"),
            ("voice", "TTS_PARTIAL"),
            ("gender", "TTS_PARTIAL"),
            ("tts_strategy", "TTS_PARTIAL"),
            ("tts_model", "TTS_PARTIAL"),
            ("bed_db", "MIXED"),
            ("dialogue_db", "MIXED"),
            ("vocal_removal", "MIXED"),
            ("mute_speech", "MIXED"),
            ("output_path", "RENDERED"),
        ],
    )
    def test_param_maps_to_earliest_stage_it_can_influence(self, param, expected):
        assert RERUN_PARAM_STAGE[param] == expected

    def test_every_mapped_stage_exists_in_the_pipeline(self):
        known = {s.value for s in STAGE_ORDER}
        assert set(RERUN_PARAM_STAGE.values()) <= known

    def test_target_language_keeps_source_transcribe_and_segment(self):
        plan = plan_rerun(RECORDED, {"target_language": "es"})
        assert plan.stage == "TRANSLATED"
        assert plan.reused_stages == ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"]

    def test_voice_keeps_the_translation(self):
        plan = plan_rerun(RECORDED, {"voice": "kore"})
        assert plan.stage == "TTS_PARTIAL"
        assert plan.reused_stages == [
            "SOURCE_READY",
            "TRANSCRIBED",
            "SEGMENTED",
            "TRANSLATED",
        ]

    def test_earliest_change_wins_over_a_later_one(self):
        plan = plan_rerun(RECORDED, {"voice": "kore", "target_language": "es"})
        assert plan.stage == "TRANSLATED"

    @pytest.mark.parametrize(
        "overrides,expected",
        [
            ({"bed_db": -18.0}, "MIXED"),
            ({"mute_speech": True}, "MIXED"),
            ({"vocal_removal": "demucs"}, "MIXED"),
            ({"context": "tech"}, "SEGMENTED"),
            ({"source_language": "fr"}, "TRANSCRIBED"),
            ({"output_path": "out/spanish.mp4"}, "RENDERED"),
            ({"tts_model": "some-other-model"}, "TTS_PARTIAL"),
            ({"translation_model": "some-other-model"}, "TRANSLATED"),
        ],
    )
    def test_single_change_maps_to_its_stage(self, overrides, expected):
        assert plan_rerun(RECORDED, overrides).stage == expected

    def test_output_path_only_reruns_from_render(self):
        plan = plan_rerun(RECORDED, {"output_path": "out/spanish.mp4"})
        assert plan.reused_stages == [
            "SOURCE_READY",
            "TRANSCRIBED",
            "SEGMENTED",
            "TRANSLATED",
            "TTS_PARTIAL",
            "ALIGNED",
            "TIMED",
            "MIXED",
        ]


# --------------------------------------------------------------------------
# Refusing to do (or silently redo) the wrong work
# --------------------------------------------------------------------------
class TestPlanRerunGuards:
    def test_unchanged_value_is_not_a_change(self):
        """Passing the recorded value back must not re-run the stage it feeds."""
        with pytest.raises(ConfigurationError, match="nothing to re-run"):
            plan_rerun(RECORDED, {"target_language": "fa"})

    def test_no_overrides_and_no_from_stage_is_refused(self):
        with pytest.raises(ConfigurationError, match="at least one changed parameter"):
            plan_rerun(RECORDED, {})

    def test_unknown_parameter_is_refused(self):
        with pytest.raises(ConfigurationError, match="cannot re-run with input_path"):
            plan_rerun(RECORDED, {"input_path": "other.mp4"})

    def test_explicit_from_stage_allows_an_unchanged_rerun(self):
        plan = plan_rerun(RECORDED, {"target_language": "fa"}, from_stage="MIXED")
        assert plan.stage == "MIXED"
        assert plan.changed == {}

    def test_from_stage_alone_is_allowed(self):
        plan = plan_rerun(RECORDED, {}, from_stage="timed")
        assert plan.stage == "TIMED"

    def test_from_stage_earlier_than_the_change_is_honoured(self):
        plan = plan_rerun(RECORDED, {"target_language": "es"}, from_stage="SEGMENTED")
        assert plan.stage == "SEGMENTED"
        assert plan.ignored_from_stage is False

    def test_from_stage_later_than_the_change_is_overridden(self):
        """Asking to start at MIXED after changing the language must not be obeyed.

        Honouring it would keep the Persian translation and re-mix it, producing
        a Persian video the user believes is Spanish — the precise failure this
        feature exists to prevent.
        """
        plan = plan_rerun(RECORDED, {"target_language": "es"}, from_stage="MIXED")
        assert plan.stage == "TRANSLATED"
        assert plan.ignored_from_stage is True

    @pytest.mark.parametrize("stage", ["COMPLETED", "FAILED"])
    def test_terminal_stages_cannot_be_re_run_from(self, stage):
        with pytest.raises(ConfigurationError, match="cannot re-run from"):
            plan_rerun(RECORDED, {}, from_stage=stage)

    def test_unknown_from_stage_is_refused(self):
        with pytest.raises(ConfigurationError, match="unknown stage"):
            plan_rerun(RECORDED, {}, from_stage="NOPE")

    def test_none_means_not_supplied_not_set_to_nothing(self):
        """A null override is "no opinion", so it cannot trigger a re-run."""
        with pytest.raises(ConfigurationError, match="at least one changed parameter"):
            plan_rerun(RECORDED, {"target_language": None})


# --------------------------------------------------------------------------
# Spelling differences must not look like changes
# --------------------------------------------------------------------------
class TestNormalizeParam:
    @pytest.mark.parametrize(
        "name,a,b",
        [
            ("target_language", "es", "ES"),
            ("target_language", "es", " es "),
            ("source_language", "en-US", "EN-us"),
            ("voice", "Kore", "kore"),
            ("bed_db", 3, 3.0),
            ("dialogue_db", "4.0", 4.0),
            ("mute_speech", "true", True),
            ("mute_speech", "no", False),
        ],
    )
    def test_equivalent_spellings_compare_equal(self, name, a, b):
        assert normalize_param(name, a) == normalize_param(name, b)

    def test_genuinely_different_values_compare_unequal(self):
        assert normalize_param("target_language", "es") != normalize_param("target_language", "fr")
        assert normalize_param("bed_db", -28.0) != normalize_param("bed_db", -18.0)
        assert normalize_param("mute_speech", True) != normalize_param("mute_speech", False)

    def test_case_and_whitespace_only_difference_is_not_reported_as_a_change(self):
        """Same value in a different spelling must not cost a re-translation."""
        recorded = {**RECORDED, "target_language": "fa", "voice": "kore"}
        with pytest.raises(ConfigurationError) as exc:
            plan_rerun(recorded, {"target_language": "FA", "voice": " Kore "})
        message = str(exc.value)
        assert "nothing to re-run" in message
        # The report names them as already matching, which is what proves the
        # normalisation ran rather than the comparison failing on spelling.
        assert "target_language (already 'fa')" in message
        assert "voice (already 'kore')" in message

    def test_a_genuinely_different_voice_in_odd_spelling_is_still_a_change(self):
        plan = plan_rerun(RECORDED, {"voice": " Kore "})
        assert plan.changed == {"voice": ("fa-narrator-01", " Kore ")}
        assert plan.stage == "TTS_PARTIAL"


# --------------------------------------------------------------------------
# The merged parameter set
# --------------------------------------------------------------------------
class TestMergedParams:
    def test_merge_keeps_unrelated_recorded_values(self):
        plan = plan_rerun(RECORDED, {"voice": "kore"})
        assert plan.merged["voice"] == "kore"
        assert plan.merged["target_language"] == "fa"
        assert plan.merged["bed_db"] == -28.0

    def test_change_set_reports_before_and_after(self):
        plan = plan_rerun(RECORDED, {"target_language": "es"})
        assert plan.changed == {"target_language": ("fa", "es")}

    def test_request_params_records_the_re_runnable_knobs(self):
        params = request_params(
            source_language="en",
            target_language="es",
            voice="kore",
            gender="auto",
            context="tech",
            tts_strategy="balanced",
            bed_db=-18.0,
            dialogue_db=4.0,
            vocal_removal="none",
            mute_speech=True,
            output_path="out/x.mp4",
        )
        assert params["target_language"] == "es"
        assert params["voice"] == "kore"
        assert params["bed_db"] == -18.0
        assert params["mute_speech"] is True
        assert set(params) <= set(RERUN_PARAM_STAGE)

    def test_request_params_omits_unset_models(self):
        params = request_params(
            source_language="en",
            target_language="fa",
            voice="narrator",
            gender="auto",
            context="auto",
            tts_strategy="balanced",
            bed_db=-28.0,
            dialogue_db=4.0,
            vocal_removal="auto",
            mute_speech=False,
            output_path=None,
        )
        assert "tts_model" not in params
        assert params["output_path"] == ""


class TestManifestParams:
    def test_recorded_params_win_when_present(self):
        m = v2manifest.JobManifest(job_id="j", params={"voice": "kore", "target_language": "es"})
        assert manifest_params(m)["voice"] == "kore"

    def test_legacy_manifest_falls_back_to_its_languages(self):
        """A manifest written before `params` existed still knows its language.

        Without the fallback, re-running such a job with `--target-lang fa` on a
        Persian job would look like a change and re-translate the whole script.
        """
        m = v2manifest.JobManifest(job_id="j", target_language="fa", source_language="en")
        m.params = {}
        params = manifest_params(m)
        assert params["target_language"] == "fa"
        assert params["source_language"] == "en"
        assert "voice" not in params

    def test_legacy_fallback_still_treats_voice_as_changed(self):
        m = v2manifest.JobManifest(job_id="j", target_language="fa")
        m.params = {}
        plan = plan_rerun(manifest_params(m), {"voice": "kore"})
        assert plan.stage == "TTS_PARTIAL"
        assert plan.changed == {"voice": (None, "kore")}


# --------------------------------------------------------------------------
# Manifest round-trip
# --------------------------------------------------------------------------
class TestManifestParamsRoundTrip:
    def test_params_survive_save_and_load(self, tmp_path: Path):
        job_dir, manifest = v2manifest.create_job(tmp_path, job_id="j")
        manifest.params = {"voice": "kore", "target_language": "es", "bed_db": -18.0}
        v2manifest.save_manifest(job_dir, manifest)

        loaded = v2manifest.load_manifest(job_dir)
        assert loaded.params["voice"] == "kore"
        assert loaded.params["target_language"] == "es"
        assert loaded.params["bed_db"] == -18.0

    def test_manifest_without_params_loads_with_an_empty_dict(self, tmp_path: Path):
        job_dir, _ = v2manifest.create_job(tmp_path, job_id="j")
        path = v2manifest.manifest_path(job_dir)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.pop("params", None)
        path.write_text(json.dumps(raw), encoding="utf-8")

        loaded = v2manifest.load_manifest(job_dir)
        assert loaded.params == {}


# --------------------------------------------------------------------------
# Artifact invalidation
# --------------------------------------------------------------------------
def _write_wav(path: Path, seconds: float = 0.1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * int(seconds * 8000))


def _build_complete_job(tmp_path: Path) -> Path:
    """A job dir with every artifact a fully-completed run would leave behind."""
    job_dir, manifest = v2manifest.create_job(tmp_path, job_id="full")
    _write_wav(job_dir / "source" / "audio.wav")
    (job_dir / "transcript" / "words.json").write_text("[]", encoding="utf-8")
    (job_dir / "transcript" / "segments.json").write_text("[]", encoding="utf-8")
    (job_dir / "translation" / "translation.json").write_text("{}", encoding="utf-8")
    _write_wav(job_dir / "tts" / "chunk-chunk-001.wav")
    (job_dir / "tts" / "chunk-chunk-001.key").write_text("abc", encoding="utf-8")
    _write_wav(job_dir / "alignment" / "combined.wav")
    (job_dir / "alignment" / "target-transcript.json").write_text("{}", encoding="utf-8")
    _write_wav(job_dir / "alignment" / "segments" / "S0001.wav")
    (job_dir / "mix" / "segment-timing.json").write_text("[]", encoding="utf-8")
    _write_wav(job_dir / "mix" / "fitted" / "S0001.fitted.wav")
    _write_wav(job_dir / "mix" / "mixed.wav")
    (job_dir / "output" / "final.mp4").write_bytes(b"\x00" * 64)
    (job_dir / "project.json").write_text(json.dumps({"project_id": "full", "segments": []}), encoding="utf-8")
    manifest.completed_stages = [s.value for s in STAGE_ORDER]
    v2manifest.save_manifest(job_dir, manifest)
    return job_dir


class TestArtifactInvalidation:
    def test_translated_rerun_drops_everything_downstream(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        deleted = invalidate_stage_artifacts(job_dir, "TRANSLATED")

        assert "translation/translation.json" in deleted
        assert "tts" in deleted
        assert "alignment" in deleted
        assert "mix" in deleted
        assert "output/final.mp4" in deleted
        # The re-run will re-transcribe, so the stale translation must be gone.
        assert not (job_dir / "translation" / "translation.json").exists()
        # ...and h_aligned must not find the previous language's transcript.
        assert not (job_dir / "alignment" / "target-transcript.json").exists()

    def test_translated_rerun_keeps_the_source_side(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        invalidate_stage_artifacts(job_dir, "TRANSLATED")

        assert (job_dir / "source" / "audio.wav").is_file()
        assert (job_dir / "transcript" / "words.json").is_file()
        assert (job_dir / "transcript" / "segments.json").is_file()
        assert (job_dir / "project.json").is_file()

    def test_voice_rerun_keeps_the_translation_but_drops_the_audio(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        deleted = invalidate_stage_artifacts(job_dir, "TTS_PARTIAL")

        assert (job_dir / "translation" / "translation.json").is_file()
        assert "translation/translation.json" not in deleted
        assert not (job_dir / "tts").exists()
        assert not (job_dir / "alignment").exists()
        assert not (job_dir / "mix").exists()
        assert not (job_dir / "output" / "final.mp4").exists()

    def test_mix_only_rerun_keeps_all_the_audio(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        deleted = invalidate_stage_artifacts(job_dir, "MIXED")

        assert deleted == ["mix", "output/final.mp4"]
        assert (job_dir / "tts" / "chunk-chunk-001.wav").is_file()
        assert (job_dir / "alignment" / "combined.wav").is_file()

    def test_render_rerun_only_drops_the_final_video(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        assert invalidate_stage_artifacts(job_dir, "RENDERED") == ["output/final.mp4"]
        assert (job_dir / "mix" / "mixed.wav").is_file()

    def test_missing_artifacts_are_not_an_error(self, tmp_path: Path):
        """A half-built job dir must not blow up the invalidation."""
        job_dir, _ = v2manifest.create_job(tmp_path, job_id="empty")
        before = {p.relative_to(job_dir).as_posix() for p in stage_artifact_paths(job_dir, "TRANSLATED")}
        deleted = set(invalidate_stage_artifacts(job_dir, "TRANSLATED"))
        # Only paths inside the plan, and only ones that were really there.
        assert deleted <= before
        assert deleted == {"tts", "alignment", "mix"}  # the pre-created empty dirs

    def test_empty_stage_directories_are_cleared(self, tmp_path: Path):
        """create_job pre-creates the subdirs; leaving them behind is untidy but
        harmless, and reporting them as invalidated is accurate."""
        job_dir, _ = v2manifest.create_job(tmp_path, job_id="empty")
        deleted = invalidate_stage_artifacts(job_dir, "TRANSLATED")
        assert set(deleted) == {"tts", "alignment", "mix"}
        assert not (job_dir / "tts").exists()

    def test_preview_and_invalidation_agree_on_the_file_set(self, tmp_path: Path):
        job_dir = _build_complete_job(tmp_path)
        planned = {p.relative_to(job_dir).as_posix() for p in stage_artifact_paths(job_dir, "TRANSLATED")}
        assert set(invalidate_stage_artifacts(job_dir, "TRANSLATED")) == planned

    def test_accepts_a_pipeline_state_enum(self, tmp_path: Path):
        from app.domain.enums import PipelineState

        job_dir = _build_complete_job(tmp_path)
        invalidate_stage_artifacts(job_dir, PipelineState.MIXED)
        assert not (job_dir / "mix").exists()


# --------------------------------------------------------------------------
# project.json derived-field reset
# --------------------------------------------------------------------------
def _project(target_language: str = "fa") -> DubbingProject:
    segs = [
        DubbingSegment(
            id=f"S{i:04d}",
            start_ms=i * 1000,
            end_ms=i * 1000 + 900,
            speaker_id="spk_1",
            source_text=f"source {i}",
            target_text=f"هدف {i}",
            generated_audio_path=f"tts/chunk-{i}.wav",
            target_audio_start_ms=i * 1000,
            target_audio_end_ms=i * 1000 + 950,
            alignment_confidence=0.9,
            status=SegmentStatus.TIMED,
        )
        for i in range(1, 3)
    ]
    return DubbingProject(
        project_id="p",
        source_media="in.mp4",
        source_language="en",
        target_language=target_language,
        segments=segs,
    )


class TestResetProjectDerived:
    def test_translated_rerun_clears_the_old_translation(self):
        project = _project()
        reset_project_derived(project, "TRANSLATED", target_language="es")
        for seg in project.segments:
            assert seg.target_text is None
            assert seg.status is SegmentStatus.TRANSCRIBED

    def test_translated_rerun_restamps_the_target_language(self):
        """Without this the translator is asked for the language it last produced."""
        project = _project("fa")
        reset_project_derived(project, "TRANSLATED", target_language="es")
        assert project.target_language == "es"

    def test_voice_rerun_keeps_the_translation(self):
        project = _project()
        reset_project_derived(project, "TTS_PARTIAL", target_language="fa")
        for seg in project.segments:
            assert seg.target_text == f"هدف {seg.id[-1]}"
            assert seg.status is SegmentStatus.TRANSLATED

    def test_voice_rerun_clears_the_audio_and_alignment_fields(self):
        project = _project()
        reset_project_derived(project, "TTS_PARTIAL", target_language="fa")
        for seg in project.segments:
            assert seg.generated_audio_path is None
            assert seg.target_audio_start_ms is None
            assert seg.target_audio_end_ms is None
            assert seg.alignment_confidence is None

    def test_source_timeline_is_never_touched(self):
        """The source side is immutable for the whole life of a job."""
        project = _project()
        before = [(s.id, s.start_ms, s.end_ms, s.speaker_id, s.source_text) for s in project.segments]
        reset_project_derived(project, "TRANSLATED", target_language="es")
        after = [(s.id, s.start_ms, s.end_ms, s.speaker_id, s.source_text) for s in project.segments]
        assert before == after

    def test_unchanged_language_is_not_restamped(self):
        project = _project("fa")
        reset_project_derived(project, "TTS_PARTIAL", target_language="fa")
        assert project.target_language == "fa"

    def test_no_target_language_leaves_the_stamp_alone(self):
        project = _project("fa")
        reset_project_derived(project, "TTS_PARTIAL")
        assert project.target_language == "fa"
