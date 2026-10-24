"""Phase 8 tests: Studio CLI defaults + full fake-provider studio run."""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from app.cli import build_parser
from app.domain.enums import SegmentStatus
from app.domain.models import WordTimestamp
from app.errors import ConfigurationError
from app.orchestration import manifest as v2manifest
from app.orchestration.runner import (
    StudioContext,
    load_project,
    prune_stages,
    resolve_voice,
    run_studio_job,
    stages_from,
)

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


def test_parser_defaults():
    args = build_parser().parse_args(["--input", "a.mp4", "--output", "b.mp4"])
    assert args.resume is False
    assert args.force_stage is None
    assert args.rerun is None
    assert args.from_stage is None
    # The re-runnable flags default to None rather than to their documented
    # values so that `--rerun` can tell "not supplied" from "supplied the same
    # value again" — passing an unchanged value through must be a no-op, not a
    # reason to re-translate. The effective defaults are applied downstream, in
    # _run_studio_mode, and are covered by test_rerun_cli.py.
    for flag in ("tts_strategy", "voice", "gender", "context", "bed_db", "dialogue_db"):
        assert getattr(args, flag) is None, flag
    assert args.mute_speech is None


def test_parser_resolves_documented_defaults_for_a_new_job():
    """A brand new job still gets fa-narrator-01 / balanced / -28.0 / 4.0."""
    from app.cli import _run_studio_mode, build_parser
    from app.config import load_config
    from app.studio.application import StudioJobRequest

    args = build_parser().parse_args(["--input", "a.mp4", "--output", "b.mp4"])
    config = load_config()

    captured: dict = {}

    class _App:
        def __enter__(self_inner):
            return self_inner

        def __exit__(self_inner, *exc):
            return False

        def run_job_sync(self_inner, req):
            captured["req"] = req
            return "final.mp4"

    import app.cli as cli

    original = cli.StudioApplication if hasattr(cli, "StudioApplication") else None
    # _run_studio_mode imports StudioApplication locally, so patch the module it
    # comes from rather than the cli namespace.
    import app.studio.application as application

    real_app = application.StudioApplication
    application.StudioApplication = lambda **kwargs: _App()
    try:
        _run_studio_mode(args, config, None, None)
    finally:
        application.StudioApplication = real_app
    if original is not None:  # pragma: no cover - cli never binds it at module level
        cli.StudioApplication = original

    req: StudioJobRequest = captured["req"]
    assert req.voice == "fa-narrator-01"
    assert req.tts_strategy == "balanced"
    assert req.bed_db == pytest.approx(-28.0)
    assert req.dialogue_db == pytest.approx(4.0)
    assert req.gender == "auto"


def test_parser_aliases():
    args = build_parser().parse_args(
        [
            "--input",
            "a.mp4",
            "--output",
            "b.mp4",
            "--source-language",
            "en-US",
            "--target-language",
            "fa-IR",
            "--tts-strategy",
            "quality",
            "--voice",
            "narrator",
            "--resume",
            "--force-stage",
            "TRANSLATED",
        ]
    )
    assert args.source_lang == "en-US" and args.target_lang == "fa-IR"
    assert args.tts_strategy == "quality" and args.voice == "narrator"
    assert args.resume is True and args.force_stage == "TRANSLATED"


def test_resolve_voice():
    assert resolve_voice("fa-narrator-01").voice_name == "Kore"
    assert resolve_voice("narrator").voice_name == "Kore"
    with pytest.raises(ConfigurationError, match="unknown voice"):
        resolve_voice("morgan-freeman")


def test_stages_from_and_prune():
    assert stages_from("TRANSLATED")[0] == "TRANSLATED"
    assert stages_from("translated")[0] == "TRANSLATED"
    assert "COMPLETED" in stages_from("SOURCE_READY")
    with pytest.raises(ConfigurationError, match="unknown stage"):
        stages_from("NOPE")
    with pytest.raises(ConfigurationError, match="cannot force-stage"):
        stages_from("COMPLETED")

    class M:
        completed_stages = ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED"]
        status = "x"
        failed_stage = "y"
        error = "z"

    m = prune_stages(M(), "SEGMENTED")
    assert m.completed_stages == ["SOURCE_READY", "TRANSCRIBED"]
    assert m.failed_stage is None and m.error is None


class FakeSTT:
    def __init__(self):
        self.calls = 0

    async def transcribe(self, audio_path, *, language=None):
        self.calls += 1
        return [
            WordTimestamp("hello.", 0, 400),
            WordTimestamp("world.", 500, 900),
            WordTimestamp("goodbye.", 1500, 1900),
        ]


class FakeTranslator:
    def __init__(self):
        self.calls = 0

    async def translate_project(self, project):
        self.calls += 1
        for s in project.segments:
            s.target_text = f"سلام {s.id}"
            s.status = SegmentStatus.TRANSLATED
        return project


class FakeTTSService:
    model = "fake-tts"

    def __init__(self):
        self.calls = 0

    async def synthesize_project(self, project, voice, tts_dir):
        self.calls += 1
        tts_dir.mkdir(parents=True, exist_ok=True)
        out = tts_dir / "chunk-001.wav"
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x01\x02" * 12000)  # 0.5s tone-ish
        for s in project.segments:
            s.status = SegmentStatus.SYNTHESIZED
        return None


class FakeTargetSTT:
    def __init__(self):
        self.calls = 0

    async def transcribe(self, audio_path, *, language=None):
        self.calls += 1
        assert language == "fa"
        return [
            WordTimestamp("سلام", 0, 300),
            WordTimestamp("s0001", 300, 600),
        ]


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


@needs_ffmpeg
async def test_studio_end_to_end_with_resume(tmp_path: Path):
    from app.domain.models import DEFAULT_VOICE_PROFILE

    src = _make_source(tmp_path / "source.mp4")
    stt, tr, tts, tstt = FakeSTT(), FakeTranslator(), FakeTTSService(), FakeTargetSTT()
    dest = tmp_path / "dubbed.mp4"
    ctx = StudioContext(
        source_language="en",
        target_language="fa",
        voice=DEFAULT_VOICE_PROFILE,
        tts_strategy="balanced",
        ffmpeg_path=Path(FFMPEG),
        input_path=src,
        final_destination=dest,
        source_transcriber=stt,
        translator=tr,
        tts_primary=tts,
        target_transcriber=tstt,
    )
    base = tmp_path / "jobs"
    final = await run_studio_job(base, "e2e", ctx)
    assert final.exists() and dest.exists()

    from app.ffmpeg import probe_media

    info = probe_media(dest)
    assert info.has_video and info.has_audio

    manifest = v2manifest.load_manifest(base / "jobs" / "e2e")
    assert "COMPLETED" in manifest.completed_stages
    for stage in (
        "SOURCE_READY",
        "TRANSCRIBED",
        "SEGMENTED",
        "TRANSLATED",
        "TTS_PARTIAL",
        "ALIGNED",
        "TIMED",
        "MIXED",
        "RENDERED",
    ):
        assert stage in manifest.completed_stages

    project = load_project(base / "jobs" / "e2e")
    assert project is not None and len(project.segments) == 1
    seg = project.segments[0]
    assert seg.target_text and seg.target_audio_end_ms > seg.target_audio_start_ms
    assert seg.status == SegmentStatus.TIMED

    # Resume: second run skips everything cached, no new provider calls.
    before = (stt.calls, tr.calls, tts.calls, tstt.calls)
    await run_studio_job(base, "e2e", ctx)
    assert (stt.calls, tr.calls, tts.calls, tstt.calls) == before


@needs_ffmpeg
async def test_studio_force_stage_reruns_downstream(tmp_path: Path):
    from app.domain.models import DEFAULT_VOICE_PROFILE

    src = _make_source(tmp_path / "source.mp4")
    stt, tr, tts, tstt = FakeSTT(), FakeTranslator(), FakeTTSService(), FakeTargetSTT()
    ctx = StudioContext(
        voice=DEFAULT_VOICE_PROFILE,
        ffmpeg_path=Path(FFMPEG),
        input_path=src,
        source_transcriber=stt,
        translator=tr,
        tts_primary=tts,
        target_transcriber=tstt,
    )
    base = tmp_path / "jobs"
    await run_studio_job(base, "force", ctx)
    assert tr.calls == 1 and tts.calls == 1
    ctx.force_stage = "TRANSLATED"
    await run_studio_job(base, "force", ctx)
    assert tr.calls == 2 and tts.calls == 2 and stt.calls == 1  # STT still cached
