"""Segment-pipeline orchestrator (quality/offline path).

Fast path (``run_audio_translation_job``) stays untouched. This module is
the new seam: segments -> translate -> TTS -> timing -> dialogue render ->
background mix -> mux. Providers are Protocols so tests use fakes and
production slots real STT/MT/TTS without touching the timing/mix core.
"""

from __future__ import annotations

import asyncio
import math
import struct
import wave
from pathlib import Path
from typing import Protocol

from app.dubbing import DubbingProject, DubbingSegment
from app.errors import InputMediaError, OutputError
from app.manifest import cache_key, is_stage_complete, mark_stage_complete
from app.mixing import assemble_dialogue_track, attenuate_pcm, mix_dialogue_with_bed, write_mono_s16_wav
from app.timing import TimingPlan, plan_segment


class SegmentTranslator(Protocol):
    async def translate(self, text: str, *, source_language: str, target_language: str) -> str: ...


class SegmentTTS(Protocol):
    async def synthesize(
        self,
        text: str,
        out_path: Path,
        *,
        voice: str | None = None,
        target_duration: float | None = None,
    ) -> float:
        """Write WAV to ``out_path``; return generated seconds."""
        ...


class PassthroughTranslator:
    """Test/dev translator: marks text without calling a provider."""

    async def translate(self, text: str, *, source_language: str, target_language: str) -> str:
        return f"[{target_language}] {text}"


class ToneTTS:
    """Deterministic fake TTS: sine tone, duration ~ text length.

    ``seconds_per_char`` lets tests force exact fits/misfits. Writes mono
    24 kHz s16 WAV with no external dependency.
    """

    def __init__(self, sample_rate: int = 24000, seconds_per_char: float = 0.06, freq: float = 220.0):
        self.sample_rate = sample_rate
        self.seconds_per_char = seconds_per_char
        self.freq = freq

    async def synthesize(self, text: str, out_path: Path, *, voice=None, target_duration=None) -> float:
        duration = max(0.3, len(text) * self.seconds_per_char)
        n = int(duration * self.sample_rate)
        samples = [
            int(8000 * math.sin(2 * math.pi * self.freq * i / self.sample_rate))
            for i in range(n)
        ]
        pcm = struct.pack(f"<{n}h", *samples)
        write_mono_s16_wav(out_path, pcm, self.sample_rate)
        with wave.open(str(out_path), "rb") as wav:
            return wav.getnframes() / float(wav.getframerate())


async def translate_project(
    project: DubbingProject,
    translator: SegmentTranslator,
) -> DubbingProject:
    for seg in project.segments:
        if seg.translated_text is None:
            seg.translated_text = await translator.translate(
                seg.source_text,
                source_language=project.source_language,
                target_language=project.target_language,
            )
            seg.status = "translated"
    return project


async def synthesize_project(
    project: DubbingProject,
    tts: SegmentTTS,
    tts_dir: Path,
    *,
    voice_for: dict[str, str] | None = None,
    concurrency: int = 4,
) -> DubbingProject:
    """Synthesize each translated segment; skips up-to-date cache entries.

    Cache key covers provider-affecting inputs (text, voice, language) so a
    single sentence can be regenerated without redoing the whole video.
    """
    tts_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(seg: DubbingSegment) -> None:
        if not seg.translated_text:
            raise OutputError(f"segment {seg.id}: nothing to synthesize (translate first)")
        voice = (voice_for or {}).get(seg.speaker_id or "", None)
        key = cache_key(seg.translated_text, voice or "", project.target_language, "tts-v1")
        out = tts_dir / f"{seg.id}-{key}.wav"
        if out.exists() and out.stat().st_size > 44 and seg.audio_path == str(out):
            # Cache hit: refresh duration from file.
            with wave.open(str(out), "rb") as wav:
                seg.generated_duration = wav.getnframes() / float(wav.getframerate())
                seg.target_duration = seg.source_duration
            seg.status = "synthesized"
            return
        async with sem:
            dur = await tts.synthesize(
                seg.translated_text, out, voice=voice, target_duration=seg.source_duration
            )
        seg.audio_path = str(out)
        seg.generated_duration = dur
        seg.target_duration = seg.source_duration
        seg.status = "synthesized"

    await asyncio.gather(*(_one(s) for s in project.segments))
    return project


def time_project(project: DubbingProject) -> list[TimingPlan]:
    plans: list[TimingPlan] = []
    for seg in project.segments:
        if seg.generated_duration is None:
            raise OutputError(f"segment {seg.id}: synthesize before timing")
        plans.append(
            plan_segment(seg.id, seg.source_start, seg.source_end, seg.generated_duration)
        )
        seg.status = "timed"
    return plans


def render_dialogue_track(
    project: DubbingProject,
    plans: list[TimingPlan],
    out_path: Path,
    *,
    sample_rate: int = 24000,
    total_duration_s: float | None = None,
) -> Path:
    """Assemble placed (unstretched-in-test) dialogue WAV.

    Production note: when ``stretch_ratio != 1`` the caller should first run
    each segment WAV through FFmpeg ``atempo`` (see
    ``stretch_segment_wavs``); this pure-Python step then places the
    already-fitted audio. Tests use ratio≈1 fixtures so no FFmpeg is needed.
    """
    if total_duration_s is None:
        total_duration_s = project.total_source_duration()
    placed: list[tuple[float, bytes]] = []
    by_id = {p.segment_id: p for p in plans}
    for seg in project.segments:
        plan = by_id[seg.id]
        if not seg.audio_path or not Path(seg.audio_path).exists():
            raise InputMediaError(f"segment {seg.id}: missing TTS audio {seg.audio_path}")
        with wave.open(str(seg.audio_path), "rb") as wav:
            pcm = wav.readframes(wav.getnframes())
            rate = wav.getframerate()
        if rate != sample_rate:
            raise OutputError(f"segment {seg.id}: rate {rate} != {sample_rate} (stretch first)")
        placed.append((plan.placed_start, pcm))
    track = assemble_dialogue_track(total_duration_s, placed, sample_rate=sample_rate)
    write_mono_s16_wav(out_path, track, sample_rate)
    for seg in project.segments:
        seg.status = "done"
    return out_path


def stretch_segment_wavs(
    ffmpeg_path: Path,
    project: DubbingProject,
    plans: list[TimingPlan],
    work_dir: Path,
) -> dict[str, Path]:
    """Per-segment atempo fit; returns {segment_id: fitted_wav}.

    Segments needing regeneration or with ratio==1 are copied unchanged
    (caller decides whether to block on the QA warnings).
    """
    from app.ffmpeg import _build_atempo_chain, probe_media
    import subprocess

    work_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for seg, plan in zip(project.segments, plans):
        src = Path(seg.audio_path or "")
        dst = work_dir / f"{seg.id}.fitted.wav"
        if not src.exists():
            raise InputMediaError(f"segment {seg.id}: missing {src}")
        if plan.stretch_ratio == 1.0 or plan.needs_regeneration:
            dst.write_bytes(src.read_bytes())
            out[seg.id] = dst
            continue
        chain = _build_atempo_chain(plan.stretch_ratio)
        cmd = [
            str(ffmpeg_path), "-nostdin", "-loglevel", "error",
            "-i", str(src), "-filter:a", chain, "-y", "-f", "wav", str(dst),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise OutputError(f"segment {seg.id}: atempo failed: {result.stderr}")
        out[seg.id] = dst
    return out


def mix_with_background_bed(
    dialogue_wav: Path,
    original_mix_wav: Path,
    out_path: Path,
    *,
    bed_db: float = -20.0,
) -> Path:
    """Mix dialogue over attenuated original (documented separator gap)."""
    from app.mixing import read_mono_s16_wav

    dialogue_pcm, rate = read_mono_s16_wav(dialogue_wav)
    bed_pcm, bed_rate = read_mono_s16_wav(original_mix_wav)
    if bed_rate != rate:
        raise OutputError(f"background rate {bed_rate} != dialogue rate {rate}")
    bed_quiet = attenuate_pcm(bed_pcm, bed_db)
    mixed = mix_dialogue_with_bed(dialogue_pcm, bed_quiet)
    write_mono_s16_wav(out_path, mixed, rate)
    return out_path
