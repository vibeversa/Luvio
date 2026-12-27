"""Main V2 pipeline executor with resume (PLAN sections 46, 58).

Stage order follows the segmented architecture:
Video -> Source STT -> Script -> Whole-script Translation -> Batched TTS
-> Target-Audio Alignment -> Segment Timing -> Audio Mix -> Final Video.

Each stage checks the manifest first; completed stages are skipped so a
failed job resumes without repeating expensive calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import wave
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.domain.enums import STAGE_ORDER, PipelineState
from app.domain.models import DEFAULT_VOICE_PROFILE, DubbingProject, DubbingSegment, VoiceProfile
from app.errors import ConfigurationError
from app.keys import ApiKeyPool
from app.orchestration import manifest as v2manifest
from app.orchestration.model_catalog import (
    DEFAULT_LIVE_TRANSLATE_FALLBACKS,
    DEFAULT_LIVE_TRANSLATE_MODEL,
    resolve_model_id,
)
from app.orchestration.rerun import context_params

LIVE_TRANSLATE_SKIPPED_STAGES: tuple[str, ...] = (
    PipelineState.TRANSCRIBED.value,
    PipelineState.SEGMENTED.value,
    PipelineState.TRANSLATED.value,
    PipelineState.TTS_PARTIAL.value,
    PipelineState.ALIGNED.value,
    PipelineState.TIMED.value,
)
from app.util.process_manager import (
    JobCancelledError,
    JobPausedError,
    current_cancel_token,
    current_job_id,
)

logger = logging.getLogger("app.orchestration.runner")

StageFn = Callable[[Path], Awaitable[None]]

from app.voice import (
    detect_speaker_voice,
    detect_speaker_voices,
)
from app.voice import (
    resolve_voice as _voice_resolve,
)


def resolve_voice(name: str, gender: str | None = None) -> VoiceProfile:
    """Look up a reusable TTS voice by id or alias."""
    return _voice_resolve(name, gender=gender)


# Profile ids that mean "a narrator for whichever gender is detected" rather than
# a deliberate pick. This is only the fallback for callers that do not set
# ``voice_pinned``: ``resolve_voice()`` maps several request strings onto these
# same two profiles (``male``/``fa-male-01``, ``female``/``fa-female-01``), so an
# id alone cannot say what the user actually asked for.
AUTO_VOICE_IDS = frozenset(
    {
        "fa-narrator-01",
        "fa-narrator-male",
        "fa-narrator-female",
        "fa-male-01",
        "fa-female-01",
        "male",
        "female",
        "narrator",
        "default",
    }
)


def is_voice_pinned(ctx: StudioContext) -> bool:
    """True when the current voice must survive gender/context detection.

    Detection and classification pick a voice only for the narrator default. A
    voice the user picked by name (``--voice puck``) is a decision, not a
    placeholder, so it is kept as-is.
    """
    if ctx.voice_pinned:
        return True
    voice_id = (ctx.voice.id or "").strip().lower()
    if not voice_id or voice_id in AUTO_VOICE_IDS or voice_id.startswith("auto-"):
        return False
    return True


def stages_from(stage: str | PipelineState) -> list[str]:
    """Stage + all later stages in execution order (for --force-stage)."""
    name = stage.value if isinstance(stage, PipelineState) else str(stage).upper()
    values = [s.value for s in STAGE_ORDER]
    if name not in values:
        raise ConfigurationError(f"unknown stage {name!r} (known: {values})")
    if name in (PipelineState.COMPLETED.value, PipelineState.FAILED.value):
        raise ConfigurationError(f"cannot force-stage {name}")
    return values[values.index(name) :]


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
    cancel_token: Any = None,
    job_id: str | None = None,
) -> list[str]:
    """Execute pending stages in order, skipping manifest-completed ones."""
    tok_cancel = current_cancel_token.set(cancel_token)
    tok_job = current_job_id.set(job_id)
    ran: list[str] = []
    try:
        for stage in order:
            if stage == PipelineState.COMPLETED:
                continue
            if cancel_token and hasattr(cancel_token, "check_cancelled"):
                cancel_token.check_cancelled()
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
                is_paused = isinstance(exc, JobPausedError) or (
                    cancel_token and hasattr(cancel_token, "is_paused") and cancel_token.is_paused()
                )
                is_cancelled = isinstance(exc, (JobCancelledError, asyncio.CancelledError)) or (
                    cancel_token and hasattr(cancel_token, "is_cancelled") and cancel_token.is_cancelled()
                )
                if is_paused:
                    try:
                        manifest = v2manifest.load_manifest(job_dir)
                        manifest.status = "PAUSED"
                        manifest.error = None
                        manifest.failed_stage = None
                        v2manifest.save_manifest(job_dir, manifest)
                        v2manifest._notify_stage_listeners(job_dir, "PAUSED", manifest)
                    except Exception:
                        pass
                elif is_cancelled:
                    v2manifest.mark_failed(job_dir, stage, "Cancelled by user")
                    try:
                        manifest = v2manifest.load_manifest(job_dir)
                        manifest.status = "CANCELLED"
                        v2manifest.save_manifest(job_dir, manifest)
                        v2manifest._notify_stage_listeners(job_dir, "CANCELLED", manifest)
                    except Exception:
                        pass
                else:
                    v2manifest.mark_failed(job_dir, stage, str(exc))
                raise
            ran.append(stage.value)
        return ran
    finally:
        current_cancel_token.reset(tok_cancel)
        current_job_id.reset(tok_job)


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
    key_pool: Any = None
    source_language: str = "en"
    target_language: str = "fa"
    voice: VoiceProfile = field(default_factory=lambda: DEFAULT_VOICE_PROFILE)
    #: The voice the caller *asked* for, kept alongside the resolved profile.
    #: The pipeline replaces `voice` during the run (speaker detection in
    #: h_source_ready, content matching in h_segmented), so this is the only
    #: stable value to record in the manifest for a later re-run to compare.
    voice_request: str = ""
    gender: str = "auto"
    pipeline_mode: str = "regular"
    tts_strategy: str = "balanced"
    live_benchmark_passed: bool = False
    ffmpeg_path: Path = Path("ffmpeg")
    audio_bitrate: str = "128k"
    bed_db: float = -28.0
    dialogue_db: float = 4.0
    context: str = "auto"
    vocal_removal: str = "auto"
    mute_speech: bool = False
    video_context: Any = None
    input_path: Path = Path("")
    final_destination: Path | None = None
    force_stage: str | None = None
    voice_pinned: bool = False
    #: Requested model overrides, recorded verbatim so a re-run can tell
    #: "same models" from "swapped the TTS model".
    gemini_model: str | None = None
    live_translate_fallbacks: list[str] | tuple[str, ...] | None = None
    translation_model: str | None = None
    transcribe_model: str | None = None
    tts_model: str | None = None
    repair_model: str | None = None
    source_transcriber: Any = None
    translator: Any = None
    repair_translator: Any = None
    tts_primary: Any = None
    tts_overflow: Any = None
    target_transcriber: Any = None
    live_translator: Any = None
    project: DubbingProject | None = None
    cancel_token: Any = None
    job_id: str = ""
    cookies_path: str | None = None
    cookies_from_browser: str | None = None


def default_studio_context(
    api_key: str | Sequence[str] | Any,
    input_path: Path,
    *,
    source_language: str = "en",
    target_language: str = "fa",
    voice: VoiceProfile = DEFAULT_VOICE_PROFILE,
    gender: str = "auto",
    context: str = "auto",
    vocal_removal: str = "auto",
    mute_speech: bool = False,
    pipeline_mode: str = "regular",
    tts_strategy: str = "balanced",
    ffmpeg_path: Path = Path("ffmpeg"),
    audio_bitrate: str = "128k",
    bed_db: float = -28.0,
    dialogue_db: float = 4.0,
    final_destination: Path | None = None,
    force_stage: str | None = None,
    gemini_model: str | None = None,
    live_translate_fallbacks: list[str] | tuple[str, ...] | None = None,
    translation_model: str | None = None,
    translation_fallbacks: list[str] | tuple[str, ...] | None = None,
    transcribe_model: str | None = None,
    transcribe_fallbacks: list[str] | tuple[str, ...] | None = None,
    tts_model: str | None = None,
    tts_fallbacks: list[str] | tuple[str, ...] | None = None,
    repair_model: str | None = None,
    repair_fallbacks: list[str] | tuple[str, ...] | None = None,
    cancel_token: Any = None,
    job_id: str = "",
    voice_pinned: bool = False,
    voice_request: str = "",
    cookies_path: str | None = None,
    cookies_from_browser: str | None = None,
) -> StudioContext:
    """Build a context with the real V2 provider stack (PLAN section 60)."""
    from app.transcription.providers.gemini_transcribe import GeminiTranscribeProvider
    from app.translation.providers.gemini_flash import GeminiFlashTranslator
    from app.translation.providers.gemini_flash_lite import GeminiFlashLiteRepair
    from app.translation.service import TranslationService
    from app.tts.providers.gemini_flash_tts import GeminiFlashTTSProvider
    from app.tts.providers.gemini_live import GeminiLiveTTSProvider
    from app.tts.service import TTSService

    key_pool = ApiKeyPool.ensure(api_key)
    mode = (pipeline_mode or "regular").strip().lower()
    if mode not in ("regular", "live_segmented", "live_translate"):
        raise ConfigurationError(f"unknown pipeline_mode {pipeline_mode!r}")

    eff_transcribe = resolve_model_id(transcribe_model) if transcribe_model else None
    eff_translation = resolve_model_id(translation_model) if translation_model else None
    eff_repair = resolve_model_id(repair_model) if repair_model else None
    eff_tts = resolve_model_id(tts_model) if tts_model else None
    eff_gemini = resolve_model_id(gemini_model) if gemini_model else DEFAULT_LIVE_TRANSLATE_MODEL

    live_translator = None
    if mode == "live_translate":
        from app.gemini import DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION, GeminiTranslator

        voice_for_live = None
        if voice_pinned and voice.voice_name and voice.voice_name.lower() not in ("mirror", "auto", "default"):
            voice_for_live = voice.voice_name
        sys_parts: list[str] = []
        if target_language.lower().startswith("fa"):
            sys_parts.append(DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION)
        if context and context.strip().lower() not in ("auto", ""):
            sys_parts.append(f"Video dubbing context / genre: {context.strip()}.")
        sys_inst = "\n".join(sys_parts) if sys_parts else None
        live_translator = GeminiTranslator(
            key_pool,
            model_name=eff_gemini,
            target_language=target_language,
            fallback_models=(
                list(live_translate_fallbacks)
                if live_translate_fallbacks is not None
                else list(DEFAULT_LIVE_TRANSLATE_FALLBACKS)
            ),
            voice_name=voice_for_live,
            system_instruction=sys_inst,
        )

    stt_kwargs: dict[str, Any] = {}
    if eff_transcribe:
        stt_kwargs["model"] = eff_transcribe
    if transcribe_fallbacks is not None:
        stt_kwargs["fallback_models"] = transcribe_fallbacks
    stt = GeminiTranscribeProvider(key_pool, **stt_kwargs)

    tr_kwargs: dict[str, Any] = {}
    if eff_translation:
        tr_kwargs["model"] = eff_translation
    if translation_fallbacks is not None:
        tr_kwargs["fallback_models"] = translation_fallbacks
    flash_tr = GeminiFlashTranslator(key_pool, **tr_kwargs)

    rep_kwargs: dict[str, Any] = {}
    if eff_repair:
        rep_kwargs["model"] = eff_repair
    if repair_fallbacks is not None:
        rep_kwargs["fallback_models"] = repair_fallbacks
    flash_rep = GeminiFlashLiteRepair(key_pool, **rep_kwargs)

    tts_kwargs: dict[str, Any] = {}
    if eff_tts:
        tts_kwargs["model"] = eff_tts
    if tts_fallbacks is not None:
        tts_kwargs["fallback_models"] = tts_fallbacks
    flash_tts = GeminiFlashTTSProvider(key_pool, **tts_kwargs)
    live_tts = GeminiLiveTTSProvider(key_pool)

    tts_service = TTSService(
        flash_tts,
        live_tts,
        strategy=tts_strategy,
        force_live_tts=(mode == "live_segmented"),
    )

    return StudioContext(
        api_key=key_pool.current_key,
        key_pool=key_pool,
        source_language=source_language,
        target_language=target_language,
        voice=voice,
        gender=gender,
        pipeline_mode=mode,
        context=context,
        vocal_removal=vocal_removal,
        mute_speech=mute_speech,
        tts_strategy=tts_strategy,
        ffmpeg_path=ffmpeg_path,
        audio_bitrate=audio_bitrate,
        bed_db=bed_db,
        dialogue_db=dialogue_db,
        input_path=input_path,
        final_destination=final_destination,
        force_stage=force_stage,
        gemini_model=gemini_model,
        live_translate_fallbacks=live_translate_fallbacks,
        translation_model=translation_model,
        transcribe_model=transcribe_model,
        tts_model=tts_model,
        repair_model=repair_model,
        source_transcriber=stt,
        translator=TranslationService(flash_tr, flash_rep),
        repair_translator=flash_rep,
        tts_primary=tts_service,
        target_transcriber=stt,
        live_translator=live_translator,
        cancel_token=cancel_token,
        job_id=job_id,
        voice_pinned=voice_pinned,
        voice_request=voice_request,
        cookies_path=cookies_path,
        cookies_from_browser=cookies_from_browser,
    )


def save_project(job_dir: Path, project: DubbingProject) -> Path:
    path = Path(job_dir) / "project.json"
    path.write_text(json.dumps(project.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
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
    *,
    resume: bool = True,
) -> Path:
    """Execute the full Studio pipeline with manifest resume.

    Returns the verified final.mp4 inside the job dir (copied to
    ctx.final_destination when set).
    """
    from app.alignment.matcher import align_segments, apply_alignment
    from app.alignment.transcriber import (
        load_target_transcript,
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
        regenerate_ids,
        rewrite_ids,
        save_timings,
    )
    from app.orchestration.quota import FALLBACK_TTS_MODEL, QuotaPlanner
    from app.transcription.service import (
        load_transcript,
        save_segments,
        save_transcript,
        words_to_segments,
    )
    from app.translation.service import save_translation
    from app.tts.chunking import plan_chunks, speaker_voice_map_for_project
    from app.tts.service import chunk_filename
    from app.util.async_subprocess import run_blocking

    pipeline_mode = (getattr(ctx, "pipeline_mode", "regular") or "regular").strip().lower()
    if pipeline_mode == "live_translate":
        if ctx.live_translator is None:
            raise ConfigurationError("studio context missing live_translator for live_translate mode")
    else:
        if ctx.source_transcriber is None or ctx.translator is None:
            raise ConfigurationError("studio context missing transcription/translation providers")
        if ctx.tts_primary is None or ctx.target_transcriber is None:
            raise ConfigurationError("studio context missing TTS/alignment providers")

    try:
        manifest = v2manifest.load_manifest(v2manifest.job_dir_for(Path(base_dir), job_id))
        if not resume and manifest.completed_stages and not ctx.force_stage:
            raise ConfigurationError(
                f"job {job_id} already exists with completed stages; pass --resume or choose a new job id"
            )
        if manifest.input_sha256 and manifest.input_sha256 != v2manifest.sha256_file(ctx.input_path):
            raise ConfigurationError("job dir belongs to a different input (hash mismatch)")
    except FileNotFoundError:
        _job_dir, manifest = v2manifest.create_job(
            Path(base_dir),
            job_id=job_id,
            input_path=ctx.input_path,
            output_path=ctx.final_destination,
            source_language=ctx.source_language,
            target_language=ctx.target_language,
        )
    job_dir = v2manifest.job_dir_for(Path(base_dir), job_id)
    if ctx.final_destination and not getattr(manifest, "output_path", None):
        manifest.output_path = str(ctx.final_destination)
    # Record what this run was asked for, so a later re-run can tell "resume as
    # before" from "re-run with new params" — see app/orchestration/rerun.py.
    manifest.source_language = ctx.source_language
    manifest.target_language = ctx.target_language
    manifest.params = {**getattr(manifest, "params", {}), **context_params(ctx)}
    manifest.mode_meta = {**getattr(manifest, "mode_meta", {}), "pipeline_mode": pipeline_mode}
    if pipeline_mode == "live_translate":
        manifest.skipped_stages = list(LIVE_TRANSLATE_SKIPPED_STAGES)
    else:
        manifest.skipped_stages = []
    v2manifest.save_manifest(job_dir, manifest)
    if ctx.force_stage:
        prune_stages(manifest, ctx.force_stage)
        v2manifest.save_manifest(job_dir, manifest)
    ctx.project = ctx.project or load_project(job_dir)
    logger.info("job %s (resume: %s)", job_id, manifest.completed_stages)

    async def h_source_ready(_: Path) -> None:
        info = await run_blocking(validate_source, ctx.input_path)
        audio_path = await run_blocking(extract_source_audio, ctx.input_path, job_dir / "source" / "audio.wav")
        manifest_now = v2manifest.load_manifest(job_dir)
        manifest_now.source_duration_ms = int(info.duration_seconds * 1000)

        # Speaker gender detection and voice matching
        if ctx.gender in ("auto", "male", "female"):
            matched_voice = None
            if ctx.gender == "auto":
                try:
                    matched_voice = detect_speaker_voice(
                        audio_path,
                        api_key=ctx.key_pool or ctx.api_key,
                        target_language=ctx.target_language,
                    )
                    logger.info("Speaker voice auto-detected: %s (name=%s)", matched_voice.id, matched_voice.voice_name)
                except Exception as exc:
                    logger.warning("Voice auto-detection failed (%s); keeping %s", exc, ctx.voice.voice_name)
            elif ctx.gender == "male":
                matched_voice = resolve_voice("fa-male-01", gender="male")
            elif ctx.gender == "female":
                matched_voice = resolve_voice("fa-female-01", gender="female")

            if matched_voice is not None:
                if is_voice_pinned(ctx):
                    logger.info(
                        "Voice %s was requested explicitly; keeping it instead of the detected %s",
                        ctx.voice.voice_name,
                        matched_voice.voice_name,
                    )
                else:
                    # Narrator default in use — adopt the detected/matched profile
                    ctx.voice = matched_voice

        # Record what the pipeline will actually synthesize with, so the job
        # summary never disagrees with the audio.
        if pipeline_mode == "live_translate" and not is_voice_pinned(ctx):
            manifest_now.models["voice"] = "Auto Match"
        else:
            manifest_now.models["voice"] = ctx.voice.voice_name

        v2manifest.save_manifest(job_dir, manifest_now)
        if pipeline_mode == "live_translate":
            from app.gemini import MAX_CHUNK_SECONDS

            est_chunks = max(1, int((info.duration_seconds + MAX_CHUNK_SECONDS - 1) // MAX_CHUNK_SECONDS))
            logger.info(
                "source %.1fs; plan: live_translate (%d chunk(s), <=%ds/chunk) -> MIXED -> RENDERED; "
                "skips TRANSCRIBED..TIMED",
                info.duration_seconds,
                est_chunks,
                int(MAX_CHUNK_SECONDS),
            )
        else:
            qplan = QuotaPlanner().plan(info.duration_seconds)
            logger.info(
                "source %.1fs; plan: STT %d + TR %d + TTS %d+%d + ALIGN %d = ~%d calls",
                info.duration_seconds,
                qplan.source_stt_requests,
                qplan.translation_requests,
                qplan.primary_tts_chunks,
                qplan.fallback_tts_chunks,
                qplan.target_alignment_requests,
                qplan.estimated_api_calls,
            )
            if qplan.fallback_tts_chunks > 0:
                logger.warning(
                    "QUOTA: %d of %d TTS chunks will use fallback model %s — "
                    "expect an audible voice/prosody shift partway through the output. "
                    "Increase --api-key pool size or split the job to avoid this.",
                    qplan.fallback_tts_chunks,
                    qplan.primary_tts_chunks + qplan.fallback_tts_chunks,
                    FALLBACK_TTS_MODEL,
                )
        v2manifest.mark_stage_complete(job_dir, "SOURCE_READY", {"audio": "source/audio.wav"})

    async def h_transcribed(_: Path) -> None:
        source_lang = (
            None
            if (not ctx.source_language or ctx.source_language.strip().lower() in ("auto", "detect", "none"))
            else ctx.source_language.strip()
        )
        words = await ctx.source_transcriber.transcribe(job_dir / "source" / "audio.wav", language=source_lang)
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

        # Content & context classification
        from app.content_classifier import classify_video_content

        full_text = " ".join(s.source_text for s in segments)
        vcontext = classify_video_content(
            full_text,
            api_key=ctx.key_pool or ctx.api_key,
            gender=ctx.gender if ctx.gender in ("male", "female") else "male",
            manual_category=ctx.context,
        )
        ctx.video_context = vcontext
        logger.info(
            "Video content classified: category=%s (tone=%s, voice=%s)",
            vcontext.category,
            vcontext.tone_and_style,
            vcontext.recommended_voice,
        )

        # If voice is auto-detected or generic narrator, match per-speaker voices
        # when 2+ speakers appear in the video; otherwise adopt context-matched profile.
        detected_vibe = getattr(ctx.voice, "vibe", None)
        unique_speakers = {s.speaker_id for s in segments if s.speaker_id}
        manifest_now = v2manifest.load_manifest(job_dir)
        if not is_voice_pinned(ctx):
            if len(unique_speakers) >= 2:
                try:
                    speaker_voices = detect_speaker_voices(
                        job_dir / "source" / "audio.wav",
                        segments,
                        api_key=ctx.key_pool or ctx.api_key,
                        target_language=ctx.target_language,
                    )
                except Exception as exc:
                    logger.warning("Multi-speaker voice detection failed (%s); falling back to single voice", exc)
                    speaker_voices = {}
                if len(speaker_voices) >= 2:
                    ctx.project.speaker_voices = speaker_voices
                    save_project(job_dir, ctx.project)
                    first_profile = next(iter(speaker_voices.values()))
                    ctx.voice = first_profile
                    assigned_names = {spk: vp.voice_name for spk, vp in speaker_voices.items()}
                    manifest_now.models["speaker_voices"] = assigned_names
                    manifest_now.models["voice"] = "Auto (" + ", ".join(assigned_names.values()) + ")"
                    logger.info("Multi-speaker voices assigned: %s", assigned_names)
                else:
                    ctx.voice = vcontext.to_voice_profile(
                        profile_id=f"ctx-{vcontext.category}",
                        speaker_vibe=detected_vibe,
                    )
                    manifest_now.models["voice"] = ctx.voice.voice_name
            else:
                ctx.project.speaker_voices = {}
                save_project(job_dir, ctx.project)
                ctx.voice = vcontext.to_voice_profile(
                    profile_id=f"ctx-{vcontext.category}",
                    speaker_vibe=detected_vibe,
                )
                manifest_now.models["voice"] = ctx.voice.voice_name
                manifest_now.models.pop("speaker_voices", None)
                logger.info(
                    "Context-tailored voice adopted: %s (name=%s, vibe=%s)",
                    ctx.voice.id,
                    ctx.voice.voice_name,
                    ctx.voice.vibe,
                )
        else:
            if ctx.project.speaker_voices:
                ctx.project.speaker_voices = {}
                save_project(job_dir, ctx.project)
            manifest_now.models["voice"] = ctx.voice.voice_name
            manifest_now.models.pop("speaker_voices", None)

        manifest_now.models["context"] = vcontext.category
        if ctx.voice.vibe:
            manifest_now.models["speaker_vibe"] = ctx.voice.vibe
        v2manifest.save_manifest(job_dir, manifest_now)

        v2manifest.mark_stage_complete(job_dir, "SEGMENTED", {"project": "project.json"})

    async def h_translated(_: Path) -> None:
        assert ctx.project is not None
        context_instr = ctx.video_context.translation_instruction if ctx.video_context else None
        if ctx.voice and ctx.voice.vibe:
            vibe_note = f"Reflect original speaker's emotional vibe and demeanor: {ctx.voice.vibe}."
            context_instr = f"{context_instr}\n{vibe_note}".strip() if context_instr else vibe_note
        try:
            await ctx.translator.translate_project(ctx.project, context_instruction=context_instr)
        except TypeError:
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
            job_dir,
            "TRANSLATED",
            {"project": "project.json", "translation": "translation/translation.json"},
        )

    async def h_tts(_: Path) -> None:
        from app.domain.enums import SegmentStatus
        from app.errors import OutputError
        from app.orchestration.ledger import QuotaLedger

        assert ctx.project is not None
        tts_dir = job_dir / "tts"
        ledger = QuotaLedger.load()
        model_name = getattr(getattr(ctx.tts_primary, "primary", None), "model", "gemini-3.1-flash-tts-preview")
        remaining_quota = ledger.remaining_for(model_name)

        if hasattr(ctx.tts_primary, "synthesize_project"):
            try:
                await ctx.tts_primary.synthesize_project(ctx.project, ctx.voice, tts_dir, remaining=remaining_quota)
            except TypeError:
                await ctx.tts_primary.synthesize_project(ctx.project, ctx.voice, tts_dir)
        else:  # provider-level (single synthesize_chunk interface)
            from app.tts.chunking import plan_chunks as _plan

            chunks = _plan(ctx.project.segments)
            by_id = {s.id: s for s in ctx.project.segments}
            for chunk in chunks:
                out = tts_dir / chunk_filename(chunk.chunk_id)
                await ctx.tts_primary.synthesize_chunk([by_id[sid] for sid in chunk.segments], ctx.voice, out)
                for sid in chunk.segments:
                    by_id[sid].status = SegmentStatus.SYNTHESIZED
        save_project(job_dir, ctx.project)

        sv_map = speaker_voice_map_for_project(ctx.project)
        chunks = plan_chunks(ctx.project.segments, speaker_voice_map=sv_map)
        expected = {c.chunk_id: tts_dir / chunk_filename(c.chunk_id) for c in chunks}
        missing = [cid for cid, wav in expected.items() if not wav.is_file() or wav.stat().st_size <= 44]
        if missing:
            raise OutputError("TTS incomplete; missing chunks: " + ", ".join(sorted(missing)))
        ledger.record_usage(model_name, count=len(expected))
        artifacts = {f"tts:{cid}": str(p.relative_to(job_dir)) for cid, p in expected.items()}
        v2manifest.mark_stage_complete(job_dir, "TTS_PARTIAL", artifacts)

    async def h_aligned(_: Path) -> None:
        from app.errors import AlignmentQualityError

        assert ctx.project is not None
        chunks = plan_chunks(
            ctx.project.segments,
            speaker_voice_map=speaker_voice_map_for_project(ctx.project),
        )
        chunk_paths = [job_dir / "tts" / chunk_filename(c.chunk_id) for c in chunks]
        combined = segment_audio.concat_wavs(chunk_paths, job_dir / "alignment" / "combined.wav")
        target_tr_file = job_dir / "alignment" / "target-transcript.json"
        words = None
        if target_tr_file.is_file() and target_tr_file.stat().st_size > 10:
            try:
                words = load_target_transcript(target_tr_file)
            except Exception as exc:
                logger.warning("Could not load cached target transcript: %s", exc)
                words = None

        if not words:
            words = await transcribe_target_audio(
                combined, language=ctx.target_language, provider=ctx.target_transcriber
            )
            save_target_transcript(words, target_tr_file)
        timings = align_segments([(s.id, s.target_text or "") for s in ctx.project.segments], words)
        timing_by_id = {t.segment_id: t for t in timings}
        for seg in ctx.project.segments:
            t = timing_by_id.get(seg.id)
            if t:
                seg.target_audio_start_ms = t.start_ms
                seg.target_audio_end_ms = t.end_ms
                seg.alignment_confidence = t.confidence
        save_project(job_dir, ctx.project)

        manifest_now = v2manifest.load_manifest(job_dir)
        overridden_ids = {
            ov["segment_id"] for ov in getattr(manifest_now, "manual_overrides", []) if ov.get("stage") == "ALIGNED"
        }

        MIN_ALIGNMENT_CONFIDENCE = 0.50
        bad = [
            t
            for t in timings
            if (t.end_ms <= t.start_ms or t.confidence < MIN_ALIGNMENT_CONFIDENCE)
            and t.segment_id not in overridden_ids
        ]
        if bad:
            raise AlignmentQualityError(
                "Low-confidence target alignment for: " + ", ".join(f"{t.segment_id}({t.confidence:.2f})" for t in bad)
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
            job_dir,
            "ALIGNED",
            {"project": "project.json", "target_transcript": "alignment/target-transcript.json"},
        )

    async def h_timed(_: Path) -> None:
        from app.media.mixing import wav_duration_ms
        from app.media.timing import SegmentTiming, plan_timing
        from app.translation.prompts import build_condense_payload

        assert ctx.project is not None
        aligned_dir = job_dir / "alignment" / "segments"
        src_by_id = {
            s.id: (aligned_dir / f"{s.id}.wav")
            if (aligned_dir / f"{s.id}.wav").exists()
            else Path(s.generated_audio_path or "")
            for s in ctx.project.segments
        }

        total_ms = v2manifest.load_manifest(job_dir).source_duration_ms or None

        # Step 1: Detect overlong segments that would be truncated by subsequent segments
        overlong: list[tuple[DubbingSegment, int, int]] = []
        for i, seg in enumerate(ctx.project.segments):
            seg_src = src_by_id.get(seg.id)
            actual_dur = (
                wav_duration_ms(seg_src)
                if (seg_src and seg_src.exists())
                else (seg.target_audio_duration_ms or seg.source_duration_ms)
            )
            seg.target_audio_start_ms = 0
            seg.target_audio_end_ms = actual_dur

            seg_speaker = seg.speaker_id or "default"
            next_start = min(
                (
                    s.start_ms
                    for s in ctx.project.segments
                    if s.id != seg.id and (s.speaker_id or "default") == seg_speaker and s.start_ms >= seg.start_ms
                ),
                default=None,
            )
            available_ms = (
                (next_start - seg.start_ms)
                if next_start is not None
                else ((total_ms - seg.start_ms) if total_ms and total_ms > seg.start_ms else seg.source_duration_ms)
            )
            safe_window = max(500, available_ms - 30)

            # Ultra-short segments (< 400ms source or <= 500ms actual) cannot be meaningfully condensed by LLM
            if seg.source_duration_ms < 400 or actual_dur <= 500:
                continue

            target_budget = max(500, min(safe_window, max(seg.source_duration_ms, int(seg.source_duration_ms * 1.15))))
            # Flag if audio exceeds safe collision window or source duration by > 15%
            if actual_dur > safe_window or actual_dur > target_budget * 1.15:
                budget_ms = max(500, min(safe_window, seg.source_duration_ms))
                overlong.append((seg, actual_dur, budget_ms))

        # Step 2: Concise Re-translation & Re-dubbing (User Ideas 2 & 3)
        from app.media.mixing import read_wav, trim_pcm_silence, write_wav

        repair_provider = ctx.repair_translator or getattr(ctx.translator, "repair", None)
        if getattr(ctx.tts_primary, "force_live_tts", False) and getattr(ctx.tts_primary, "overflow", None) is not None:
            tts_provider = ctx.tts_primary.overflow
        else:
            tts_provider = getattr(ctx.tts_primary, "primary", ctx.tts_primary)

        if overlong and repair_provider is not None and tts_provider is not None:
            logger.info("Timing: %d segments exceed duration budget by >15%%; condensing & re-dubbing", len(overlong))
            flagged_payload = [
                {
                    "id": s.id,
                    "source": s.source_text,
                    "target": s.target_text,
                    "target_ms": actual_ms,
                    "target_duration_ms": budget_ms,
                }
                for s, actual_ms, budget_ms in overlong
            ]
            try:
                condense_req = build_condense_payload(
                    flagged_payload,
                    source_language=ctx.source_language,
                    target_language=ctx.target_language,
                )
                repaired_output = await repair_provider.repair_payload(condense_req)
                repaired_items = {
                    str(item["id"]): str(item.get("target", "")).strip()
                    for item in repaired_output.get("segments", [])
                    if item.get("id") and item.get("target")
                }

                # Re-synthesize each condensed segment (bounded to 1 attempt per segment)
                for seg, old_dur, budget_ms in overlong:
                    new_text = repaired_items.get(seg.id)
                    if not new_text or new_text.strip() == (seg.target_text or "").strip():
                        logger.info("Re-dub skipped for %s: condensed text unchanged", seg.id)
                        continue
                    old_text = seg.target_text
                    seg.target_text = new_text
                    out_wav = aligned_dir / f"{seg.id}.wav"
                    tmp_wav = aligned_dir / f"{seg.id}.condensed.tmp.wav"
                    word_count = max(1, len(new_text.split()))
                    max_reasonable_ms = max(budget_ms * 2, old_dur + 1500, word_count * 900 + 1500)
                    try:
                        await tts_provider.synthesize_chunk([seg], ctx.voice, tmp_wav)
                        try:
                            pcm_rd, rate_rd = read_wav(tmp_wav)
                            trimmed_rd = trim_pcm_silence(
                                pcm_rd, rate_rd, threshold=200, leading=True, trailing=True, pad_ms=80
                            )
                            if len(trimmed_rd) != len(pcm_rd):
                                write_wav(tmp_wav, trimmed_rd, rate_rd)
                        except Exception:
                            pass
                        new_dur = wav_duration_ms(tmp_wav)
                        if new_dur <= 0 or new_dur > max_reasonable_ms:
                            seg.target_text = old_text
                            if tmp_wav.exists():
                                tmp_wav.unlink()
                            logger.warning(
                                "Re-dubbed segment %s rejected: runaway/invalid duration %d ms "
                                "(max_reasonable=%d ms, budget=%d ms, words=%d); keeping original",
                                seg.id,
                                new_dur,
                                max_reasonable_ms,
                                budget_ms,
                                word_count,
                            )
                        elif new_dur < old_dur:
                            tmp_wav.replace(out_wav)
                            seg.target_audio_start_ms = 0
                            seg.target_audio_end_ms = new_dur
                            src_by_id[seg.id] = out_wav
                            logger.info(
                                "Re-dubbed segment %s accepted: shortened %d ms -> %d ms (budget: %d ms)",
                                seg.id,
                                old_dur,
                                new_dur,
                                budget_ms,
                            )
                        else:
                            seg.target_text = old_text
                            if tmp_wav.exists():
                                tmp_wav.unlink()
                            logger.warning(
                                "Re-dubbed segment %s rejected: did not shorten audio (%d ms -> %d ms, budget: %d ms); keeping original",
                                seg.id,
                                old_dur,
                                new_dur,
                                budget_ms,
                            )
                    except Exception as redub_err:
                        seg.target_text = old_text
                        if tmp_wav.exists():
                            tmp_wav.unlink()
                        logger.warning("Re-dubbing segment %s failed: %s; keeping original", seg.id, redub_err)
            except Exception as exc:
                logger.warning("Concise re-translation batch failed: %s; falling back to atempo fit", exc)

        PREFERRED_MAX_ATEMPO = 1.12
        MAX_SAFE_ATEMPO = 1.30
        MAX_FALLBACK_ATEMPO = 1.50

        # Step 3: Plan timings with exact collision-avoiding stretch ratios
        timings: list[SegmentTiming] = []
        for i, seg in enumerate(ctx.project.segments):
            seg_src = src_by_id.get(seg.id)
            actual_dur = (
                wav_duration_ms(seg_src)
                if (seg_src and seg_src.exists())
                else (seg.target_audio_duration_ms or seg.source_duration_ms)
            )
            seg_speaker = seg.speaker_id or "default"
            next_start = min(
                (
                    s.start_ms
                    for s in ctx.project.segments
                    if s.id != seg.id and (s.speaker_id or "default") == seg_speaker and s.start_ms >= seg.start_ms
                ),
                default=None,
            )
            available_ms = (
                (next_start - seg.start_ms)
                if next_start is not None
                else ((total_ms - seg.start_ms) if total_ms and total_ms > seg.start_ms else seg.source_duration_ms)
            )
            collision_budget_ms = max(500, available_ms - 30)
            budget_ms = max(
                500, min(collision_budget_ms, max(seg.source_duration_ms, int(seg.source_duration_ms * 1.15)))
            )

            base_plan = plan_timing(seg.id, seg.source_duration_ms, actual_dur)
            if actual_dur <= budget_ms:
                # If a segment is noticeably shorter than its source window (< 78%),
                # apply a very gentle pitch-preserving slow-down (down to 0.88x) so
                # speech fills the window naturally instead of leaving awkward dead air.
                if (
                    seg.source_duration_ms >= 1500
                    and actual_dur >= 900
                    and actual_dur < int(seg.source_duration_ms * 0.78)
                ):
                    slow_ratio = max(0.88, actual_dur / float(seg.source_duration_ms))
                    timing = SegmentTiming(
                        segment_id=seg.id,
                        source_ms=seg.source_duration_ms,
                        target_ms=actual_dur,
                        deviation=base_plan.deviation,
                        action="atempo",
                        forced_ratio=slow_ratio,
                    )
                elif base_plan.action in ("accept", "atempo"):
                    timing = base_plan
                else:
                    timing = SegmentTiming(
                        segment_id=seg.id,
                        source_ms=seg.source_duration_ms,
                        target_ms=actual_dur,
                        deviation=base_plan.deviation,
                        action="accept",
                    )
            else:
                required_ratio = actual_dur / max(1, budget_ms)
                collision_ratio = actual_dur / max(1, collision_budget_ms)
                if collision_ratio <= PREFERRED_MAX_ATEMPO and required_ratio > PREFERRED_MAX_ATEMPO:
                    # Prefer natural pacing (<= 1.12x) whenever trailing silence absorbs it cleanly.
                    timing = SegmentTiming(
                        segment_id=seg.id,
                        source_ms=seg.source_duration_ms,
                        target_ms=actual_dur,
                        deviation=base_plan.deviation,
                        action="atempo",
                        forced_ratio=min(PREFERRED_MAX_ATEMPO, max(1.0, collision_ratio)),
                    )
                elif required_ratio <= MAX_SAFE_ATEMPO:
                    timing = SegmentTiming(
                        segment_id=seg.id,
                        source_ms=seg.source_duration_ms,
                        target_ms=actual_dur,
                        deviation=base_plan.deviation,
                        action="atempo",
                        forced_ratio=required_ratio,
                    )
                else:
                    applied_ratio = min(max(required_ratio, collision_ratio), MAX_FALLBACK_ATEMPO)
                    logger.warning(
                        "Segment %s exceeds safe atempo ratio (required=%.2fx, collision_ratio=%.2fx); applying bounded speedup %.2fx",
                        seg.id,
                        required_ratio,
                        collision_ratio,
                        applied_ratio,
                    )
                    timing = SegmentTiming(
                        segment_id=seg.id,
                        source_ms=seg.source_duration_ms,
                        target_ms=actual_dur,
                        deviation=base_plan.deviation,
                        action="atempo",
                        forced_ratio=applied_ratio,
                    )
            timings.append(timing)

        save_timings(timings, job_dir / "mix" / "segment-timing.json")

        # Step 4: Fit segments with atempo so they finish before next segment
        fitted = await run_blocking(
            fit_segments_atempo,
            ctx.ffmpeg_path,
            {t.segment_id: t for t in timings},
            src_by_id,
            job_dir / "mix" / "fitted",
            enforce_fit=True,
            max_safe_speedup=MAX_FALLBACK_ATEMPO,
        )
        for seg in ctx.project.segments:
            seg.generated_audio_path = str(fitted[seg.id])
        apply_timings(ctx.project, timings)
        save_project(job_dir, ctx.project)
        rw = rewrite_ids(timings)
        rg = regenerate_ids(timings)
        if rw or rg:
            logger.info("timing summary: flagged rewrite=%s regenerate=%s", len(rw), len(rg))
        v2manifest.mark_stage_complete(
            job_dir,
            "TIMED",
            {"project": "project.json", "timing": "mix/segment-timing.json"},
        )

    async def h_mixed(_: Path) -> None:
        assert ctx.project is not None
        fitted = {s.id: Path(job_dir) / "mix" / "fitted" / f"{s.id}.fitted.wav" for s in ctx.project.segments}
        durations = {sid: wav_duration_ms(p) for sid, p in fitted.items()}

        from app.media.onset import calculate_segment_placements

        source_audio = job_dir / "source" / "audio.wav"
        transcript_words = job_dir / "transcript" / "words.json"
        placements_ms = calculate_segment_placements(
            ctx.project,
            durations,
            source_audio_path=source_audio if source_audio.exists() else None,
            transcript_path=transcript_words if transcript_words.exists() else None,
        )

        total_ms = v2manifest.load_manifest(job_dir).source_duration_ms or None
        # Persist master-clock alignment report for inspection & QA.
        timing_by_id: dict[str, Any] = {}
        timing_path = job_dir / "mix" / "segment-timing.json"
        if timing_path.is_file():
            try:
                for item in json.loads(timing_path.read_text(encoding="utf-8")):
                    if isinstance(item, dict) and item.get("segment_id"):
                        timing_by_id[str(item["segment_id"])] = item
            except (OSError, json.JSONDecodeError):
                pass
        alignment_rows = []
        for seg in ctx.project.segments:
            placed_start = placements_ms.get(seg.id, seg.start_ms)
            fitted_dur = durations.get(seg.id, 0)
            t_info = timing_by_id.get(seg.id, {})
            src_dur = max(1, seg.source_duration_ms)
            raw_ratio = t_info.get("forced_ratio")
            stretch_ratio = float(raw_ratio) if raw_ratio is not None else round(fitted_dur / src_dur, 3)
            alignment_rows.append(
                {
                    "segment_id": seg.id,
                    "source_start_ms": seg.start_ms,
                    "source_end_ms": seg.end_ms,
                    "target_start_ms": placed_start,
                    "target_end_ms": placed_start + fitted_dur,
                    "actual_audio_start_ms": placed_start,
                    "actual_audio_end_ms": placed_start + fitted_dur,
                    "alignment_error_ms": placed_start - seg.start_ms,
                    "duration_delta_ms": fitted_dur - seg.source_duration_ms,
                    "time_stretch_ratio": stretch_ratio,
                    "segment_status": seg.status.value if hasattr(seg.status, "value") else str(seg.status),
                }
            )
        (job_dir / "mix" / "alignment-report.json").write_text(
            json.dumps(alignment_rows, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        dialogue = await run_blocking(
            render_dialogue_track,
            ctx.project,
            fitted,
            job_dir / "mix" / "dialogue.wav",
            total_duration_ms=total_ms,
            placements_ms=placements_ms,
        )
        raw_bed = await run_blocking(
            extract_source_audio,
            ctx.input_path,
            job_dir / "mix" / "background.wav",
            sample_rate=_dialogue_rate(dialogue),
            channels=1,
        )
        bed = raw_bed

        # Check vocal separation (if requested / available)
        from app.media.separation import get_vocal_separator

        separator = get_vocal_separator(ctx.vocal_removal)
        if separator.is_available():
            sep_res = await run_blocking(separator.separate, raw_bed, job_dir / "mix" / "separation")
            if sep_res.success and sep_res.background_path and sep_res.background_path.exists():
                bed = sep_res.background_path
                logger.info("Using vocal-separated background track: %s", bed)

        windows = speech_windows_ms(
            ctx.project,
            durations,
            placements_ms=placements_ms,
            head_padding_ms=150,
            tail_padding_ms=200,
            merge_gap_ms=600,
        )
        await run_blocking(
            mix_final,
            dialogue,
            bed,
            job_dir / "mix" / "mixed.wav",
            windows,
            dialogue_db=ctx.dialogue_db,
            bed_db=ctx.bed_db,
            mute_speech=ctx.mute_speech,
        )
        v2manifest.mark_stage_complete(job_dir, "MIXED", {"mixed": "mix/mixed.wav"})

    async def h_rendered(_: Path) -> None:
        final = await run_blocking(
            render_final,
            ctx.ffmpeg_path,
            ctx.input_path,
            job_dir / "mix" / "mixed.wav",
            final_output_path(job_dir),
            audio_bitrate=ctx.audio_bitrate,
            title=ctx.input_path.stem,
            audio_language=ctx.target_language,
        )
        v2manifest.mark_stage_complete(job_dir, "RENDERED", {"final": str(final.relative_to(job_dir))})

    async def h_mixed_live_translate(_: Path) -> None:
        assert ctx.live_translator is not None
        source_audio = job_dir / "source" / "audio.wav"
        live_out = job_dir / "tts" / "live-translated.wav"
        ckpt_dir = job_dir / "tts" / "live-chunks"
        meta = await ctx.live_translator.translate_wav_chunked(
            source_audio,
            live_out,
            checkpoint_dir=ckpt_dir,
            ffmpeg_path=ctx.ffmpeg_path,
        )
        # Final utterance recovery (never appends digital silence to the input stream).
        from app.orchestration.live_recovery import detect_speech_gaps, recover_final_utterance

        (job_dir / "mix").mkdir(parents=True, exist_ok=True)
        raw_gap_report = detect_speech_gaps(source_audio, live_out, label="raw_pre_recovery")
        (job_dir / "mix" / "streaming-gap-report-raw.json").write_text(
            json.dumps(raw_gap_report, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        recovery_report: dict[str, Any] = {"status": "skipped_no_providers"}
        live_tts_for_recovery = getattr(ctx.tts_primary, "live", None) or getattr(
            ctx.tts_primary, "overflow", None
        )
        if (
            ctx.source_transcriber is not None
            and live_tts_for_recovery is not None
            and ctx.key_pool is not None
            and (meta.get("input_transcript") or meta.get("output_transcript"))
        ):
            src_dur_ms = int(v2manifest.load_manifest(job_dir).source_duration_ms or meta.get("input_duration_ms") or 0)
            recovery_report = await recover_final_utterance(
                source_audio=source_audio,
                live_audio=live_out,
                work_dir=job_dir / "tts" / "live-recovery",
                source_transcriber=ctx.source_transcriber,
                live_tts_provider=live_tts_for_recovery,
                key_pool=ctx.key_pool,
                voice=ctx.voice,
                live_input_transcript=str(meta.get("input_transcript", "")),
                live_output_transcript=str(meta.get("output_transcript", "")),
                source_language=ctx.source_language,
                target_language=ctx.target_language,
                source_duration_ms=src_dur_ms,
                ffmpeg_path=ctx.ffmpeg_path,
                best_effort=True,
            )
            if recovery_report.get("status") == "recovered":
                meta["duration_ms"] = int(wav_duration_ms(live_out))
                meta["total_drift_ms"] = meta["duration_ms"] - int(meta.get("input_duration_ms") or 0)
        final_gap_report = detect_speech_gaps(source_audio, live_out, label="final_post_recovery")
        gap_report = {"raw": raw_gap_report, "final": final_gap_report}
        (job_dir / "mix" / "final-utterance-recovery.json").write_text(
            json.dumps(recovery_report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (job_dir / "mix" / "streaming-gap-report-final.json").write_text(
            json.dumps(final_gap_report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (job_dir / "mix" / "streaming-gap-report.json").write_text(
            json.dumps(gap_report, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        manifest_now = v2manifest.load_manifest(job_dir)
        manifest_now.artifacts["live_translated_audio"] = str(live_out.relative_to(job_dir))
        manifest_now.models["live_translate"] = str(meta.get("model_used", ""))
        manifest_now.mode_meta = {
            **getattr(manifest_now, "mode_meta", {}),
            "pipeline_mode": "live_translate",
            "live_translated_audio": meta,
            "final_utterance_recovery": recovery_report,
            "streaming_gap_report": gap_report,
        }
        v2manifest.save_manifest(job_dir, manifest_now)

        raw_bed = await run_blocking(
            extract_source_audio,
            ctx.input_path,
            job_dir / "mix" / "background.wav",
            sample_rate=_dialogue_rate(live_out),
            channels=1,
        )
        bed = raw_bed
        from app.media.separation import get_vocal_separator

        separator = get_vocal_separator(ctx.vocal_removal)
        if separator.is_available():
            sep_res = await run_blocking(separator.separate, raw_bed, job_dir / "mix" / "separation")
            if sep_res.success and sep_res.background_path and sep_res.background_path.exists():
                bed = sep_res.background_path
                logger.info("Using vocal-separated background track: %s", bed)

        dur_ms = int(wav_duration_ms(live_out))
        windows = [(0, max(1, dur_ms))] if dur_ms > 0 else []
        await run_blocking(
            mix_final,
            live_out,
            bed,
            job_dir / "mix" / "mixed.wav",
            windows,
            dialogue_db=ctx.dialogue_db,
            bed_db=ctx.bed_db,
            mute_speech=ctx.mute_speech,
        )
        v2manifest.mark_stage_complete(
            job_dir,
            "MIXED",
            {
                "mixed": "mix/mixed.wav",
                "live_translated_audio": str(live_out.relative_to(job_dir)),
            },
        )

    async def h_rendered_live_translate(_: Path) -> None:
        from app.errors import MuxError
        from app.ffmpeg import probe_media
        from app.media.render import DEFAULT_DURATION_TOLERANCE_S, wav_peak
        from app.orchestration.live_recovery import (
            STATUS_FAILED_MEDIA_INTEGRITY,
            STATUS_FAILED_MUX,
            build_finalization_report,
        )
        from app.quality.checks import check_final_audio, check_final_video

        mixed_audio = job_dir / "mix" / "mixed.wav"
        final_path = final_output_path(job_dir)
        manifest_now = v2manifest.load_manifest(job_dir)
        mode_meta = dict(getattr(manifest_now, "mode_meta", {}) or {})
        rec_report = dict(mode_meta.get("final_utterance_recovery") or {})
        gap_bundle = dict(mode_meta.get("streaming_gap_report") or {})
        raw_gap = dict(gap_bundle.get("raw") or {})
        fin_gap = dict(gap_bundle.get("final") or {})

        def _persist_finalization(report: dict[str, Any]) -> None:
            (job_dir / "mix").mkdir(parents=True, exist_ok=True)
            (job_dir / "mix" / "live-translate-finalization.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            m = v2manifest.load_manifest(job_dir)
            m.mode_meta = {
                **getattr(m, "mode_meta", {}),
                "finalization": report,
                "finalization_status": report["status"],
                "deliverable": report["deliverable"],
                "quality_passed": report["quality_passed"],
            }
            v2manifest.save_manifest(job_dir, m)

        # 1. Pre-mux technical audio integrity check (hard gate).
        mixed_info = await run_blocking(probe_media, mixed_audio)
        mixed_issues = check_final_audio(mixed_info, peak=wav_peak(mixed_audio))
        source_info = await run_blocking(probe_media, ctx.input_path)
        source_dur_ms = int(round(source_info.duration_seconds * 1000))
        mixed_dur_ms = int(round(mixed_info.duration_seconds * 1000))
        if mixed_issues:
            report = build_finalization_report(
                status=STATUS_FAILED_MEDIA_INTEGRITY,
                deliverable=False,
                source_duration_ms=source_dur_ms,
                final_audio_duration_ms=mixed_dur_ms,
                final_video_duration_ms=0,
                mixed_audio_valid=False,
                video_stream_present=source_info.has_video,
                audio_stream_present=mixed_info.has_audio,
                mux_succeeded=False,
                strict_sync_issues=[],
                deliverability_issues=[f"mixed audio failed gates: {', '.join(mixed_issues)}"],
                duration_tolerance_s=DEFAULT_DURATION_TOLERANCE_S,
                recovery_report=rec_report,
                raw_gap_report=raw_gap,
                final_gap_report=fin_gap,
            )
            _persist_finalization(report)
            raise MuxError(f"mixed audio failed gates: {', '.join(mixed_issues)}")

        # 2. Mux video + mixed audio (hard gate on genuine mux failure;
        # allow_video_pad=False preserves source video duration without cloning frames).
        try:
            final = await run_blocking(
                render_final,
                ctx.ffmpeg_path,
                ctx.input_path,
                mixed_audio,
                final_path,
                audio_bitrate=ctx.audio_bitrate,
                title=ctx.input_path.stem,
                audio_language=ctx.target_language,
                validate=False,
                allow_video_pad=False,
            )
        except Exception as exc:
            report = build_finalization_report(
                status=STATUS_FAILED_MUX,
                deliverable=False,
                source_duration_ms=source_dur_ms,
                final_audio_duration_ms=mixed_dur_ms,
                final_video_duration_ms=0,
                mixed_audio_valid=True,
                video_stream_present=False,
                audio_stream_present=False,
                mux_succeeded=False,
                strict_sync_issues=[],
                deliverability_issues=[str(exc)],
                duration_tolerance_s=DEFAULT_DURATION_TOLERANCE_S,
                recovery_report=rec_report,
                raw_gap_report=raw_gap,
                final_gap_report=fin_gap,
            )
            _persist_finalization(report)
            raise

        # 3. Post-mux technical integrity check (never publish corrupt/streamless MP4).
        final_info = await run_blocking(probe_media, final)
        final_dur_ms = int(round(final_info.duration_seconds * 1000))
        deliverability_issues: list[str] = []
        if not final_info.has_video:
            deliverability_issues.append("missing video stream")
        if not final_info.has_audio:
            deliverability_issues.append("missing audio stream")
        if final_info.duration_seconds <= 0:
            deliverability_issues.append("invalid zero/negative duration")
        if deliverability_issues:
            final.unlink(missing_ok=True)
            report = build_finalization_report(
                status=STATUS_FAILED_MEDIA_INTEGRITY,
                deliverable=False,
                source_duration_ms=source_dur_ms,
                final_audio_duration_ms=mixed_dur_ms,
                final_video_duration_ms=final_dur_ms,
                mixed_audio_valid=True,
                video_stream_present=final_info.has_video,
                audio_stream_present=final_info.has_audio,
                mux_succeeded=True,
                strict_sync_issues=[],
                deliverability_issues=deliverability_issues,
                duration_tolerance_s=DEFAULT_DURATION_TOLERANCE_S,
                recovery_report=rec_report,
                raw_gap_report=raw_gap,
                final_gap_report=fin_gap,
            )
            _persist_finalization(report)
            raise MuxError(f"final video failed integrity gates: {', '.join(deliverability_issues)}")

        # 4. Strict sync validation remains active and truthfully reported.
        strict_sync_issues = check_final_video(
            source_info, final_info, duration_tolerance_s=DEFAULT_DURATION_TOLERANCE_S
        )
        final_audio_ms = final_dur_ms if mixed_dur_ms > final_dur_ms else mixed_dur_ms
        report = build_finalization_report(
            status="SUCCESS",
            deliverable=True,
            source_duration_ms=source_dur_ms,
            final_audio_duration_ms=final_audio_ms,
            final_video_duration_ms=final_dur_ms,
            mixed_audio_valid=True,
            video_stream_present=final_info.has_video,
            audio_stream_present=final_info.has_audio,
            mux_succeeded=True,
            strict_sync_issues=strict_sync_issues,
            deliverability_issues=[],
            duration_tolerance_s=DEFAULT_DURATION_TOLERANCE_S,
            recovery_report=rec_report,
            raw_gap_report=raw_gap,
            final_gap_report=fin_gap,
            allow_video_pad=False,
            pre_mux_audio_duration_ms=mixed_dur_ms,
        )
        _persist_finalization(report)
        if report["status"] == "SUCCESS_WITH_WARNINGS":
            logger.warning(
                "live_translate delivered with quality warnings (deliverable=True, quality_passed=False): %s",
                "; ".join(report["warnings"]),
            )
        else:
            logger.info("live_translate delivered cleanly (deliverable=True, quality_passed=True)")

        v2manifest.mark_stage_complete(
            job_dir,
            "RENDERED",
            {
                "final": str(final.relative_to(job_dir)),
                "finalization": "mix/live-translate-finalization.json",
            },
        )

    if pipeline_mode == "live_translate":
        handlers = {
            "SOURCE_READY": h_source_ready,
            "MIXED": h_mixed_live_translate,
            "RENDERED": h_rendered_live_translate,
        }
    else:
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
    await run_stages(job_dir, handlers, cancel_token=ctx.cancel_token, job_id=job_id)

    final = final_output_path(job_dir)
    if not final.exists():
        from app.errors import OutputError

        raise OutputError("studio run finished without final.mp4")
    if ctx.final_destination is not None and ctx.final_destination != final:
        ctx.final_destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(final, ctx.final_destination)
    v2manifest.mark_stage_complete(job_dir, "COMPLETED", {"final": str(final.relative_to(job_dir))})
    return final
