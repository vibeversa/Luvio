"""Main V2 pipeline executor with resume (PLAN sections 46, 58).

Stage order follows the segmented architecture:
Video -> Source STT -> Script -> Whole-script Translation -> Batched TTS
-> Target-Audio Alignment -> Segment Timing -> Audio Mix -> Final Video.

Each stage checks the manifest first; completed stages are skipped so a
failed job resumes without repeating expensive calls.
"""

from __future__ import annotations

import json
import logging
import shutil
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.domain.enums import STAGE_ORDER, PipelineState
from app.domain.models import DEFAULT_VOICE_PROFILE, DubbingProject, VoiceProfile
from app.errors import ConfigurationError
from app.orchestration import manifest as v2manifest

logger = logging.getLogger("app.orchestration.runner")

StageFn = Callable[[Path], Awaitable[None]]

VOICE_PROFILES: dict[str, VoiceProfile] = {
    "fa-narrator-01": DEFAULT_VOICE_PROFILE,
    "narrator": DEFAULT_VOICE_PROFILE,
}


def resolve_voice(name: str) -> VoiceProfile:
    """Look up a reusable TTS voice by id (PLAN section 43)."""
    try:
        return VOICE_PROFILES[name]
    except KeyError:
        raise ConfigurationError(
            f"unknown voice {name!r} (known: {sorted(VOICE_PROFILES)})"
        ) from None


def stages_from(stage: str | PipelineState) -> list[str]:
    """Stage + all later stages in execution order (for --force-stage)."""
    name = stage.value if isinstance(stage, PipelineState) else str(stage).upper()
    values = [s.value for s in STAGE_ORDER]
    if name not in values:
        raise ConfigurationError(f"unknown stage {name!r} (known: {values})")
    if name in (PipelineState.COMPLETED.value, PipelineState.FAILED.value):
        raise ConfigurationError(f"cannot force-stage {name}")
    return values[values.index(name):]


def prune_stages(manifest: Any, stage: str | PipelineState) -> Any:
    """Drop a stage and everything after it from completed_stages."""
    doomed = set(stages_from(stage))
    manifest.completed_stages = [s for s in manifest.completed_stages if s not in doomed]
    manifest.status = PipelineState.SOURCE_READY.value
    manifest.failed_stage = None
    manifest.error = None
    return manifest


async def run_stages(
    job_dir: Path,
    handlers: dict[str, StageFn],
    *,
    order: tuple[PipelineState, ...] = STAGE_ORDER,
) -> list[str]:
    """Execute pending stages in order, skipping manifest-completed ones."""
    ran: list[str] = []
    for stage in order:
        if stage == PipelineState.COMPLETED:
            continue
        if v2manifest.is_stage_complete(job_dir, stage):
            logger.info("skip %s (cached)", stage.value)
            continue
        fn = handlers.get(stage.value)
        if fn is None:
            logger.info("skip %s (no handler)", stage.value)
            continue
        logger.info("run %s", stage.value)
        try:
            await fn(job_dir)
        except Exception as exc:
            v2manifest.mark_failed(job_dir, stage, str(exc))
            raise
        ran.append(stage.value)
    return ran


def pending_stages(job_dir: Path) -> list[str]:
    try:
        done = set(v2manifest.load_manifest(job_dir).completed_stages)
    except FileNotFoundError:
        done = set()
    return [s.value for s in STAGE_ORDER if s.value not in done]


@dataclass
class StudioContext:
    """Wiring for a Studio run. Providers are protocols (fakes in tests)."""

    api_key: str = ""
    source_language: str = "en"
    target_language: str = "fa"
    voice: VoiceProfile = field(default_factory=lambda: DEFAULT_VOICE_PROFILE)
    tts_strategy: str = "balanced"
    live_benchmark_passed: bool = False
    ffmpeg_path: Path = Path("ffmpeg")
    audio_bitrate: str = "128k"
    bed_db: float = -20.0
    input_path: Path = Path("")
    final_destination: Path | None = None
    force_stage: str | None = None
    source_transcriber: Any = None
    translator: Any = None
    repair_translator: Any = None
    tts_primary: Any = None
    tts_overflow: Any = None
    target_transcriber: Any = None
    project: DubbingProject | None = None


def default_studio_context(
    api_key: str,
    input_path: Path,
    *,
    source_language: str = "en",
    target_language: str = "fa",
    voice: VoiceProfile = DEFAULT_VOICE_PROFILE,
    tts_strategy: str = "balanced",
    ffmpeg_path: Path = Path("ffmpeg"),
    audio_bitrate: str = "128k",
    bed_db: float = -20.0,
    final_destination: Path | None = None,
    force_stage: str | None = None,
    translation_model: str | None = None,
    translation_fallbacks: list[str] | tuple[str, ...] | None = None,
    transcribe_model: str | None = None,
    transcribe_fallbacks: list[str] | tuple[str, ...] | None = None,
    tts_model: str | None = None,
    tts_fallbacks: list[str] | tuple[str, ...] | None = None,
    repair_model: str | None = None,
    repair_fallbacks: list[str] | tuple[str, ...] | None = None,
) -> StudioContext:
    """Build a context with the real V2 provider stack (PLAN section 60)."""
    from app.transcription.providers.gemini_transcribe import GeminiTranscribeProvider
    from app.translation.providers.gemini_flash import GeminiFlashTranslator
    from app.translation.providers.gemini_flash_lite import GeminiFlashLiteRepair
    from app.translation.service import TranslationService
    from app.tts.providers.gemini_flash_tts import GeminiFlashTTSProvider
    from app.tts.providers.gemini_live import GeminiLiveTTSProvider
    from app.tts.service import TTSService

    stt_kwargs: dict[str, Any] = {}
    if transcribe_model:
        stt_kwargs["model"] = transcribe_model
    if transcribe_fallbacks is not None:
        stt_kwargs["fallback_models"] = transcribe_fallbacks
    stt = GeminiTranscribeProvider(api_key, **stt_kwargs)

    tr_kwargs: dict[str, Any] = {}
    if translation_model:
        tr_kwargs["model"] = translation_model
    if translation_fallbacks is not None:
        tr_kwargs["fallback_models"] = translation_fallbacks
    flash_tr = GeminiFlashTranslator(api_key, **tr_kwargs)

    rep_kwargs: dict[str, Any] = {}
    if repair_model:
        rep_kwargs["model"] = repair_model
    if repair_fallbacks is not None:
        rep_kwargs["fallback_models"] = repair_fallbacks
    flash_rep = GeminiFlashLiteRepair(api_key, **rep_kwargs)

    tts_kwargs: dict[str, Any] = {}
    if tts_model:
        tts_kwargs["model"] = tts_model
    if tts_fallbacks is not None:
        tts_kwargs["fallback_models"] = tts_fallbacks
    flash_tts = GeminiFlashTTSProvider(api_key, **tts_kwargs)

    return StudioContext(
        api_key=api_key,
        source_language=source_language,
        target_language=target_language,
        voice=voice,
        tts_strategy=tts_strategy,
        ffmpeg_path=ffmpeg_path,
        audio_bitrate=audio_bitrate,
        bed_db=bed_db,
        input_path=input_path,
        final_destination=final_destination,
        force_stage=force_stage,
        source_transcriber=stt,
        translator=TranslationService(flash_tr, flash_rep),
        tts_primary=TTSService(flash_tts, GeminiLiveTTSProvider(api_key), strategy=tts_strategy),
        target_transcriber=stt,
    )


def save_project(job_dir: Path, project: DubbingProject) -> Path:
    path = Path(job_dir) / "project.json"
    path.write_text(
        json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return path


def load_project(job_dir: Path) -> DubbingProject | None:
    path = Path(job_dir) / "project.json"
    if not path.exists():
        return None
    return DubbingProject.from_dict(json.loads(path.read_text(encoding="utf-8")))


def _dialogue_rate(dialogue_path: Path) -> int:
    with wave.open(str(dialogue_path), "rb") as w:
        return w.getframerate()


async def run_studio_job(
    base_dir: Path,
    job_id: str,
    ctx: StudioContext,
) -> Path:
    """Execute the full Studio pipeline with manifest resume.

    Returns the verified final.mp4 inside the job dir (copied to
    ctx.final_destination when set).
    """
    from app.alignment.matcher import align_segments, apply_alignment
    from app.alignment.transcriber import (
        save_target_transcript,
        transcribe_target_audio,
    )
    from app.media import segment_audio
    from app.media.extract import extract_source_audio
    from app.media.mixing import (
        mix_final,
        render_dialogue_track,
        speech_windows_ms,
        wav_duration_ms,
    )
    from app.media.probe import validate_source
    from app.media.render import final_output_path, render_final
    from app.media.timing import (
        apply_timings,
        fit_segments_atempo,
        plan_project,
        regenerate_ids,
        rewrite_ids,
        save_timings,
    )
    from app.orchestration.quota import QuotaPlanner
    from app.transcription.service import (
        load_transcript,
        save_segments,
        save_transcript,
        words_to_segments,
    )
    from app.translation.service import save_translation
    from app.tts.chunking import plan_chunks
    from app.tts.service import chunk_filename

    if ctx.source_transcriber is None or ctx.translator is None:
        raise ConfigurationError("studio context missing transcription/translation providers")
    if ctx.tts_primary is None or ctx.target_transcriber is None:
        raise ConfigurationError("studio context missing TTS/alignment providers")

    try:
        manifest = v2manifest.load_manifest(v2manifest.job_dir_for(Path(base_dir), job_id))
        if manifest.input_sha256 and manifest.input_sha256 != v2manifest.sha256_file(ctx.input_path):
            raise ConfigurationError("job dir belongs to a different input (hash mismatch)")
    except FileNotFoundError:
        _job_dir, manifest = v2manifest.create_job(
            Path(base_dir),
            job_id=job_id,
            input_path=ctx.input_path,
            source_language=ctx.source_language,
            target_language=ctx.target_language,
        )
    job_dir = v2manifest.job_dir_for(Path(base_dir), job_id)
    if ctx.force_stage:
        prune_stages(manifest, ctx.force_stage)
        v2manifest.save_manifest(job_dir, manifest)
    ctx.project = ctx.project or load_project(job_dir)
    logger.info("job %s (resume: %s)", job_id, manifest.completed_stages)

    async def h_source_ready(_: Path) -> None:
        info = validate_source(ctx.input_path)
        audio = extract_source_audio(ctx.input_path, job_dir / "source" / "audio.wav")
        manifest_now = v2manifest.load_manifest(job_dir)
        manifest_now.source_duration_ms = int(info.duration_seconds * 1000)
        v2manifest.save_manifest(job_dir, manifest_now)
        qplan = QuotaPlanner().plan(info.duration_seconds)
        logger.info(
            "source %.1fs; plan: STT %d + TR %d + TTS %d+%d + ALIGN %d = ~%d calls",
            info.duration_seconds, qplan.source_stt_requests, qplan.translation_requests,
            qplan.primary_tts_chunks, qplan.fallback_tts_chunks,
            qplan.target_alignment_requests, qplan.estimated_api_calls,
        )
        v2manifest.mark_stage_complete(job_dir, "SOURCE_READY", {"audio": "source/audio.wav"})

    async def h_transcribed(_: Path) -> None:
        words = await ctx.source_transcriber.transcribe(
            job_dir / "source" / "audio.wav", language=ctx.source_language
        )
        save_transcript(words, job_dir / "transcript" / "words.json")
        if hasattr(ctx.source_transcriber, "model_used") and ctx.source_transcriber.model_used:
            manifest_now = v2manifest.load_manifest(job_dir)
            manifest_now.models["transcribe"] = ctx.source_transcriber.model_used
            v2manifest.save_manifest(job_dir, manifest_now)
        v2manifest.mark_stage_complete(job_dir, "TRANSCRIBED", {"transcript": "transcript/words.json"})

    async def h_segmented(_: Path) -> None:
        words = load_transcript(job_dir / "transcript" / "words.json")
        segments = words_to_segments(words)
        ctx.project = DubbingProject(
            project_id=job_id,
            source_media=str(ctx.input_path),
            source_language=ctx.source_language,
            target_language=ctx.target_language,
            segments=segments,
        )
        save_segments(segments, job_dir / "transcript" / "segments.json")
        save_project(job_dir, ctx.project)
        v2manifest.mark_stage_complete(job_dir, "SEGMENTED", {"project": "project.json"})

    async def h_translated(_: Path) -> None:
        assert ctx.project is not None
        await ctx.translator.translate_project(ctx.project)
        actual_tr_model = None
        if hasattr(ctx.translator, "primary") and hasattr(ctx.translator.primary, "model_used"):
            actual_tr_model = ctx.translator.primary.model_used
        elif hasattr(ctx.translator, "model_used"):
            actual_tr_model = ctx.translator.model_used

        if actual_tr_model:
            ctx.project.translation_model = actual_tr_model
            manifest_now = v2manifest.load_manifest(job_dir)
            manifest_now.models["translation"] = actual_tr_model
            v2manifest.save_manifest(job_dir, manifest_now)

        save_project(job_dir, ctx.project)
        save_translation(
            {"segments": [{"id": s.id, "target": s.target_text} for s in ctx.project.segments]},
            job_dir / "translation" / "translation.json",
        )
        v2manifest.mark_stage_complete(
            job_dir, "TRANSLATED",
            {"project": "project.json", "translation": "translation/translation.json"},
        )

    async def h_tts(_: Path) -> None:
        from app.domain.enums import SegmentStatus

        assert ctx.project is not None
        tts_dir = job_dir / "tts"
        if hasattr(ctx.tts_primary, "synthesize_project"):
            await ctx.tts_primary.synthesize_project(ctx.project, ctx.voice, tts_dir)
        else:  # provider-level (single synthesize_chunk interface)
            from app.tts.chunking import plan_chunks as _plan

            chunks = _plan(ctx.project.segments)
            by_id = {s.id: s for s in ctx.project.segments}
            for chunk in chunks:
                out = tts_dir / chunk_filename(chunk.chunk_id)
                await ctx.tts_primary.synthesize_chunk(
                    [by_id[sid] for sid in chunk.segments], ctx.voice, out
                )
                for sid in chunk.segments:
                    by_id[sid].status = SegmentStatus.SYNTHESIZED
        save_project(job_dir, ctx.project)
        first = next(iter(sorted(tts_dir.glob("*.wav"))), None)
        if first is None:
            from app.errors import OutputError

            raise OutputError("TTS produced no audio")
        v2manifest.mark_stage_complete(
            job_dir, "TTS_PARTIAL", {"tts_sample": str(first.relative_to(job_dir))}
        )

    async def h_aligned(_: Path) -> None:
        assert ctx.project is not None
        chunks = plan_chunks(ctx.project.segments)
        chunk_paths = [job_dir / "tts" / chunk_filename(c.chunk_id) for c in chunks]
        combined = segment_audio.concat_wavs(chunk_paths, job_dir / "alignment" / "combined.wav")
        words = await transcribe_target_audio(
            combined, language=ctx.target_language, provider=ctx.target_transcriber
        )
        save_target_transcript(words, job_dir / "alignment" / "target-transcript.json")
        timings = align_segments(
            [(s.id, s.target_text or "") for s in ctx.project.segments], words
        )
        apply_alignment(ctx.project, timings)
        out = segment_audio.split_all_chunks(
            [(p, c.segments) for p, c in zip(chunk_paths, chunks)],
            {t.segment_id: t for t in timings},
            job_dir / "alignment" / "segments",
        )
        for seg in ctx.project.segments:
            seg.generated_audio_path = str(out[seg.id])
        save_project(job_dir, ctx.project)
        v2manifest.mark_stage_complete(
            job_dir, "ALIGNED",
            {"project": "project.json", "target_transcript": "alignment/target-transcript.json"},
        )

    async def h_timed(_: Path) -> None:
        assert ctx.project is not None
        timings = plan_project(ctx.project)
        save_timings(timings, job_dir / "mix" / "segment-timing.json")
        aligned_dir = job_dir / "alignment" / "segments"
        src_by_id = {
            s.id: (aligned_dir / f"{s.id}.wav")
            if (aligned_dir / f"{s.id}.wav").exists()
            else Path(s.generated_audio_path or "")
            for s in ctx.project.segments
        }
        fitted = fit_segments_atempo(
            ctx.ffmpeg_path,
            {t.segment_id: t for t in timings},
            src_by_id,
            job_dir / "mix" / "fitted",
        )
        for seg in ctx.project.segments:
            seg.generated_audio_path = str(fitted[seg.id])
        apply_timings(ctx.project, timings)
        save_project(job_dir, ctx.project)
        rw = rewrite_ids(timings)
        rg = regenerate_ids(timings)
        if rw or rg:
            logger.warning("timing flags rewrite=%s regenerate=%s", rw, rg)
        v2manifest.mark_stage_complete(
            job_dir, "TIMED",
            {"project": "project.json", "timing": "mix/segment-timing.json"},
        )

    async def h_mixed(_: Path) -> None:
        assert ctx.project is not None
        fitted = {
            s.id: Path(job_dir) / "mix" / "fitted" / f"{s.id}.fitted.wav"
            for s in ctx.project.segments
        }
        total_ms = v2manifest.load_manifest(job_dir).source_duration_ms or None
        dialogue = render_dialogue_track(
            ctx.project, fitted, job_dir / "mix" / "dialogue.wav",
            total_duration_ms=total_ms,
        )
        bed = extract_source_audio(
            ctx.input_path, job_dir / "mix" / "background.wav",
            sample_rate=_dialogue_rate(dialogue), channels=1,
        )
        durations = {sid: wav_duration_ms(p) for sid, p in fitted.items()}
        mixed = mix_final(
            dialogue, bed, job_dir / "mix" / "mixed.wav",
            speech_windows_ms(ctx.project, durations), bed_db=ctx.bed_db,
        )
        v2manifest.mark_stage_complete(job_dir, "MIXED", {"mixed": "mix/mixed.wav"})

    async def h_rendered(_: Path) -> None:
        final = render_final(
            ctx.ffmpeg_path, ctx.input_path, job_dir / "mix" / "mixed.wav",
            final_output_path(job_dir),
            audio_bitrate=ctx.audio_bitrate,
            title=ctx.input_path.stem,
            audio_language=ctx.target_language,
        )
        v2manifest.mark_stage_complete(
            job_dir, "RENDERED", {"final": str(final.relative_to(job_dir))}
        )

    handlers = {
        "SOURCE_READY": h_source_ready,
        "TRANSCRIBED": h_transcribed,
        "SEGMENTED": h_segmented,
        "TRANSLATED": h_translated,
        "TTS_PARTIAL": h_tts,
        "ALIGNED": h_aligned,
        "TIMED": h_timed,
        "MIXED": h_mixed,
        "RENDERED": h_rendered,
    }
    await run_stages(job_dir, handlers)

    final = final_output_path(job_dir)
    if not final.exists():
        from app.errors import OutputError

        raise OutputError("studio run finished without final.mp4")
    if ctx.final_destination is not None and ctx.final_destination != final:
        ctx.final_destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(final, ctx.final_destination)
    manifest_done = v2manifest.load_manifest(job_dir)
    if "COMPLETED" not in manifest_done.completed_stages:
        manifest_done.completed_stages.append("COMPLETED")
        manifest_done.status = PipelineState.COMPLETED.value
        v2manifest.save_manifest(job_dir, manifest_done)
    return final
