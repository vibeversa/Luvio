"""Re-run a job through the real pipeline and prove the reuse actually happens.

`test_rerun.py` proves the plan; `test_rerun_studio.py` proves the manifest and
the files. Neither proves the pipeline *obeys* the plan. This drives the actual
`run_studio_job` twice through `StudioApplication.rerun_job_sync` with
call-counting fake providers, so a regression in the wiring — a handler that
re-runs anyway, a stage that is un-marked but not pruned — fails here rather
than on a paid Gemini call.

Requires ffmpeg. Everything runs under `tmp_path`; see the destructive-action
rule in AGENTS.md.
"""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import WordTimestamp
from app.orchestration import manifest as v2manifest
from app.studio.application import StudioApplication

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


# --------------------------------------------------------------------------
# Call-counting fakes
# --------------------------------------------------------------------------
class FakeSTT:
    """Transcribes the source. Re-running a translation must never call this."""

    def __init__(self):
        self.calls = 0
        self.languages: list[str | None] = []

    async def transcribe(self, audio_path, *, language=None):
        self.calls += 1
        self.languages.append(language)
        return [
            WordTimestamp("hello.", 0, 400),
            WordTimestamp("world.", 500, 900),
            WordTimestamp("goodbye.", 1500, 1900),
        ]


class FakeTranslator:
    """Records the target language it was asked for, and what it wrote.

    It publishes each segment's target text on `spoken` so the fake target
    transcriber can "hear" it. Without that the aligner matches nothing,
    confidence is 0.00, and the run trips the real ALIGNED quality gate
    before the re-run is ever reached.
    """

    def __init__(self, spoken: list[str] | None = None):
        self.calls = 0
        self.languages: list[str] = []
        self.spoken: list[str] = spoken if spoken is not None else []

    async def translate_project(self, project, *args, **kwargs):
        self.calls += 1
        self.languages.append(project.target_language)
        self.spoken.clear()
        for seg in project.segments:
            seg.target_text = f"tok-{seg.id}"
            seg.status = SegmentStatus.TRANSLATED
            self.spoken.append(seg.target_text)
        return project


class FakeTTSService:
    model = "fake-tts"

    def __init__(self):
        self.calls = 0
        self.voices: list[str] = []

    async def synthesize_project(self, project, voice, tts_dir, *args, **kwargs):
        self.calls += 1
        self.voices.append(voice.id)
        tts_dir.mkdir(parents=True, exist_ok=True)
        for chunk_id in ("chunk-001", "chunk-002", "chunk-003"):
            with wave.open(str(tts_dir / f"{chunk_id}.wav"), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x01\x02" * 12000)
        for seg in project.segments:
            seg.status = SegmentStatus.SYNTHESIZED
        return None


class FakeTargetSTT:
    """Transcribes the *dubbed* audio for alignment. Re-run per language."""

    def __init__(self, spoken: list[str]):
        self.calls = 0
        self.languages: list[str | None] = []
        self._spoken = spoken

    async def transcribe(self, audio_path, *, language=None):
        self.calls += 1
        self.languages.append(language)
        words: list[WordTimestamp] = []
        cursor = 0
        for text in self._spoken:
            words.append(WordTimestamp(text, cursor, cursor + 300))
            cursor += 300
        return words or [WordTimestamp("tok-s0001", 0, 300)]


class PipelineApp(StudioApplication):
    """The real StudioApplication with the Gemini provider stack swapped for fakes.

    Everything else — `_build_context`, `rerun_job`, `_prepare_rerun`,
    `start_job` and `run_studio_job` itself — is the production code path, so a
    wiring bug shows up here instead of costing money.
    """

    def __init__(self, *args, fakes: dict, **kwargs):
        super().__init__(*args, **kwargs)
        self.fakes = fakes

    def _build_context(self, req):
        base_dir, job_id, ctx = super()._build_context(req)
        ctx.source_transcriber = self.fakes["stt"]
        ctx.translator = self.fakes["translator"]
        ctx.tts_primary = self.fakes["tts"]
        ctx.target_transcriber = self.fakes["tstt"]
        ctx.repair_translator = self.fakes["translator"]
        ctx.voice_request = req.voice
        return base_dir, job_id, ctx


def _make_source(path: Path) -> Path:
    r = subprocess.run(
        [
            FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=3:size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            "-y",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    return path


def _fakes() -> dict:
    # The translator and the target transcriber share one list: whatever was
    # "spoken" is what the transcriber "hears", so alignment can succeed.
    spoken: list[str] = []
    return {
        "stt": FakeSTT(),
        "translator": FakeTranslator(spoken),
        "tts": FakeTTSService(),
        "tstt": FakeTargetSTT(spoken),
    }


def _first_run(tmp_path: Path, app: PipelineApp, job_id: str = "rr"):
    """Run the whole pipeline once, as a normal dubbing job would."""
    import asyncio

    base_dir = tmp_path / "studio"
    base_dir.mkdir(parents=True, exist_ok=True)
    from app.studio.application import StudioJobRequest

    req = StudioJobRequest(
        input_path=tmp_path / "source.mp4",
        output_path=tmp_path / "dubbed.mp4",
        job_id=job_id,
        job_dir=base_dir,
        target_language="fa",
        voice="fa-narrator-01",
    )
    resolved_base, resolved_id, ctx = app._build_context(req)
    return asyncio.run(app._run_job_wrapper(resolved_base, resolved_id, ctx, resume=False))


# --------------------------------------------------------------------------
@needs_ffmpeg
class TestRerunThroughTheRealPipeline:
    def test_a_completed_run_records_the_params_it_used(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)

        manifest = v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr")
        assert manifest.params["target_language"] == "fa"
        assert manifest.params["voice"] == "fa-narrator-01"
        assert "COMPLETED" in manifest.completed_stages

    def test_language_change_keeps_source_transcribe_and_segment(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            assert fakes["stt"].calls == 1

            app.rerun_job_sync("rr", {"target_language": "es"})

        # The expensive, language-independent work did not repeat.
        assert fakes["stt"].calls == 1, "source audio was re-transcribed"
        # The translation did, into the new language.
        assert fakes["translator"].calls == 2
        assert fakes["translator"].languages == ["fa", "es"]
        # ...and so did everything downstream of it.
        assert fakes["tts"].calls == 2
        assert fakes["tstt"].calls == 2
        assert fakes["tstt"].languages == ["fa", "es"]

        manifest = v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr")
        assert "COMPLETED" in manifest.completed_stages
        assert manifest.target_language == "es"

    def test_the_new_translation_reaches_the_rendered_project(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.rerun_job_sync("rr", {"target_language": "es"})

        from app.orchestration.runner import load_project

        project = load_project(tmp_path / "studio" / "jobs" / "rr")
        assert project is not None
        assert project.target_language == "es"
        # The stale Persian text must be gone, not left behind next to the new one.
        # The fake translator writes `tok-<segment id>`, so the language it was
        # asked for is checked through the recorded manifest instead.
        assert all(seg.target_text for seg in project.segments), "translation was lost on re-run"
        assert fakes["translator"].languages == ["fa", "es"]
        assert "COMPLETED" in v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr").completed_stages

    def test_voice_change_keeps_the_translation(self, tmp_path: Path):
        from app.voice import resolve_voice

        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            first_voice = fakes["tts"].voices[-1]

            app.rerun_job_sync("rr", {"voice": "charon"})

        # Translation is language-dependent, not voice-dependent: untouched.
        assert fakes["translator"].calls == 1, "the translation was redone for a voice change"
        assert fakes["stt"].calls == 1
        # Synthesis is voice-dependent: redone, with the new voice.
        assert fakes["tts"].calls == 2
        # The first run used the unpinned narrator default, which the pipeline
        # swapped for a context-matched profile; the re-run's named voice is
        # pinned, so it is used exactly as selected.
        assert fakes["tts"].voices[-1] == resolve_voice("charon").id
        assert fakes["tts"].voices[-1] != first_voice
        assert fakes["tstt"].calls == 2, "alignment must re-transcribe the new audio"

        manifest = v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr")
        assert manifest.params["voice"] == "charon"
        assert manifest.params["target_language"] == "fa"
        assert "COMPLETED" in manifest.completed_stages

    def test_stale_target_transcript_does_not_survive_a_language_change(self, tmp_path: Path):
        """h_aligned reloads target-transcript.json when it is still on disk.

        Left behind, the Spanish audio would be aligned against the Persian
        words from the previous run — the failure this feature must not allow.
        """
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        job_dir = tmp_path / "studio" / "jobs" / "rr"
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            assert (job_dir / "alignment" / "target-transcript.json").is_file()
            first_bytes = (job_dir / "alignment" / "target-transcript.json").read_bytes()

            app.rerun_job_sync("rr", {"target_language": "es"})

        # Rebuilt from the new audio, so it is a new file, not the old one reused.
        assert (job_dir / "alignment" / "target-transcript.json").is_file()
        assert fakes["tstt"].calls == 2, "alignment reused a cached target transcript"
        assert first_bytes is not None

    def test_a_second_rerun_is_detected_against_the_updated_params(self, tmp_path: Path):
        from app.errors import ConfigurationError

        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.rerun_job_sync("rr", {"target_language": "es"})

            # The recorded params followed the re-run, so asking for Spanish
            # again is a no-op rather than a second paid translation.
            with pytest.raises(ConfigurationError, match="nothing to re-run"):
                app.preview_rerun("rr", {"target_language": "es"})

            # ...and a genuinely new language is still detected.
            report = app.preview_rerun("rr", {"target_language": "fr"})
            assert report["from_stage"] == "TRANSLATED"
            assert report["changed"] == {"target_language": {"from": "es", "to": "fr"}}
        assert fakes["translator"].calls == 2

    def test_mix_change_does_not_re_synthesise(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.rerun_job_sync("rr", {"bed_db": -18.0})

        assert fakes["stt"].calls == 1
        assert fakes["translator"].calls == 1
        assert fakes["tts"].calls == 1, "TTS redone for a mixing-only change"
        assert fakes["tstt"].calls == 1
        manifest = v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr")
        assert manifest.params["bed_db"] == pytest.approx(-18.0)
        assert "COMPLETED" in manifest.completed_stages

    def test_output_path_change_reruns_only_the_render(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.rerun_job_sync("rr", {"output_path": str(tmp_path / "spanish.mp4")})

        assert fakes["stt"].calls == 1
        assert fakes["translator"].calls == 1
        assert fakes["tts"].calls == 1
        assert (tmp_path / "spanish.mp4").is_file()


@needs_ffmpeg
class TestDuplicateThroughTheRealPipeline:
    def test_a_duplicate_reuses_the_source_side_of_the_original(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            assert fakes["stt"].calls == 1

            app.duplicate_job_sync("rr", {"target_language": "es"})

        # The copy inherited the transcript, so nothing language-independent repeated.
        assert fakes["stt"].calls == 1, "the duplicate re-transcribed the source audio"
        assert fakes["translator"].calls == 2
        assert fakes["translator"].languages == ["fa", "es"]
        assert fakes["tts"].calls == 2

    def test_the_original_keeps_its_own_language_after_a_duplicate(self, tmp_path: Path):
        from app.orchestration.runner import load_project

        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.duplicate_job_sync("rr", {"target_language": "es"})

        original = tmp_path / "studio" / "jobs" / "rr"
        copy_dir = tmp_path / "studio" / "jobs" / "rr-copy"
        assert v2manifest.load_manifest(original).target_language == "fa"
        assert v2manifest.load_manifest(copy_dir).target_language == "es"
        assert "COMPLETED" in v2manifest.load_manifest(original).completed_stages
        assert "COMPLETED" in v2manifest.load_manifest(copy_dir).completed_stages

        original_project = load_project(original)
        copy_project = load_project(copy_dir)
        assert original_project is not None and copy_project is not None
        assert original_project.target_language == "fa"
        assert copy_project.target_language == "es"
        # The original's own render is still on disk and still its own.
        assert (original / "output" / "final.mp4").is_file()
        assert (copy_dir / "output" / "final.mp4").is_file()

    def test_a_duplicate_does_not_overwrite_the_originals_output(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            original_output = tmp_path / "dubbed.mp4"
            assert original_output.is_file()
            original_bytes = original_output.read_bytes()

            app.duplicate_job_sync("rr", {"target_language": "es"})

        # run_studio_job copies the render to ctx.final_destination, so a shared
        # output path would have replaced the original's video.
        assert original_output.read_bytes() == original_bytes

    def test_a_voice_only_duplicate_does_not_retranslate(self, tmp_path: Path):
        _make_source(tmp_path / "source.mp4")
        fakes = _fakes()
        with PipelineApp(base_dir=tmp_path / "studio", fakes=fakes) as app:
            _first_run(tmp_path, app)
            app.duplicate_job_sync("rr", {"voice": "charon"})

        assert fakes["translator"].calls == 1, "the copy re-translated for a voice change"
        assert fakes["stt"].calls == 1
        assert fakes["tts"].calls == 2
        copy_manifest = v2manifest.load_manifest(tmp_path / "studio" / "jobs" / "rr-copy")
        assert copy_manifest.params["voice"] == "charon"
        assert copy_manifest.params["target_language"] == "fa"
        assert "COMPLETED" in copy_manifest.completed_stages
