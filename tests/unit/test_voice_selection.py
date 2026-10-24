"""A voice the user picked by name must survive the pipeline.

Regression cover for: selecting `puck` in Studio, but the job summary (and the
audio itself) coming out as Charon. Gender detection and content classification
used to overwrite the resolved profile unconditionally, because the guard read
`ctx.gender in ("male", "female", "auto")` — always true, since `auto` is the
default.
"""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import VoiceProfile, WordTimestamp
from app.orchestration import manifest as v2manifest
from app.orchestration.runner import (
    StudioContext,
    is_voice_pinned,
    run_studio_job,
)
from app.voice import is_generic_voice_request, resolve_voice

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


# --------------------------------------------------------------- request kind ---


def test_only_the_narrator_default_is_generic():
    for request in ("", "auto", "default", "narrator", "fa-narrator-01", "male", "female"):
        assert is_generic_voice_request(request) is True, request


def test_a_named_voice_is_never_generic():
    for request in ("puck", "charon", "fenrir", "kore", "aoede", "fa-male-puck", "fa-female-01"):
        assert is_generic_voice_request(request) is False, request


def test_request_kind_is_case_and_space_insensitive():
    assert is_generic_voice_request("  Narrator ") is True
    assert is_generic_voice_request(" PUCK ") is False
    assert is_generic_voice_request(None) is True


# ------------------------------------------------------------------- pinning ---


def test_named_voice_is_pinned():
    assert is_voice_pinned(StudioContext(voice=resolve_voice("puck"), voice_pinned=True)) is True


def test_detected_voice_is_not_pinned():
    detected = VoiceProfile(
        id="auto-detected",
        model="m",
        voice_name="Charon",
        audio_profile="",
        scene="",
        director_notes="",
    )
    assert is_voice_pinned(StudioContext(voice=detected)) is False


def test_narrator_default_is_not_pinned():
    assert is_voice_pinned(StudioContext(voice=resolve_voice("fa-narrator-01"))) is False
    assert is_voice_pinned(StudioContext(voice=resolve_voice("narrator"))) is False


def test_pinned_flag_overrides_a_default_profile_id():
    # `fa-male-01` and `male` resolve to the same object, so the id alone cannot
    # say whether the user asked for it; an explicit request pins it.
    ctx = StudioContext(voice=resolve_voice("fa-male-01"), voice_pinned=True)
    assert is_voice_pinned(ctx) is True


# ---------------------------------------------------------------- end-to-end ---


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
    async def translate_project(self, project):
        for s in project.segments:
            s.target_text = f"سلام {s.id}"
            s.status = SegmentStatus.TRANSLATED
        return project


class RecordingTTS:
    """Records the voice profile actually handed to the TTS provider."""

    def __init__(self):
        self.voice_names: list[str] = []

    async def synthesize_project(self, project, voice, tts_dir):
        self.voice_names.append(voice.voice_name)
        tts_dir.mkdir(parents=True, exist_ok=True)
        with wave.open(str(tts_dir / "chunk-001.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(b"\x01\x02" * 12000)
        for s in project.segments:
            s.status = SegmentStatus.SYNTHESIZED
        return None


class FakeTargetSTT:
    async def transcribe(self, audio_path, *, language=None):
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


async def _run(
    tmp_path: Path, monkeypatch, *, voice, voice_pinned, job_id
) -> tuple[RecordingTTS, v2manifest.JobManifest]:
    """Run the pipeline to completion with a detection that always says Charon."""
    detected = resolve_voice("fa-male-01")
    monkeypatch.setattr(
        "app.orchestration.runner.detect_speaker_voice",
        lambda *a, **k: detected,
    )
    src = _make_source(tmp_path / f"{job_id}.mp4")
    tts = RecordingTTS()
    base = tmp_path / "jobs"
    ctx = StudioContext(
        source_language="en",
        target_language="fa",
        voice=voice,
        voice_pinned=voice_pinned,
        gender="auto",
        context="tech",
        ffmpeg_path=Path(FFMPEG),
        input_path=src,
        final_destination=tmp_path / f"{job_id}-dubbed.mp4",
        source_transcriber=FakeSTT(),
        translator=FakeTranslator(),
        tts_primary=tts,
        target_transcriber=FakeTargetSTT(),
    )
    await run_studio_job(base, job_id, ctx)
    return tts, v2manifest.load_manifest(base / "jobs" / job_id)


@needs_ffmpeg
async def test_selected_voice_reaches_tts_and_the_summary(tmp_path: Path, monkeypatch):
    tts, manifest = await _run(
        tmp_path,
        monkeypatch,
        voice=resolve_voice("puck"),
        voice_pinned=True,
        job_id="pinned",
    )
    # Detection said Charon; the pinned request wins, in the audio and in the UI.
    assert tts.voice_names == ["Puck"]
    assert manifest.models["voice"] == "Puck"


@needs_ffmpeg
async def test_narrator_default_still_follows_detection(tmp_path: Path, monkeypatch):
    tts, manifest = await _run(
        tmp_path,
        monkeypatch,
        voice=resolve_voice("fa-narrator-01"),
        voice_pinned=False,
        job_id="auto",
    )
    assert tts.voice_names == ["Charon"]
    assert manifest.models["voice"] == "Charon"
