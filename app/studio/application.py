"""StudioApplication service layer for youtube-dub.

Serves as the single seam between the CLI, the Web Studio UI, and the V2 Orchestrator.
Neither the CLI nor the Web Studio reaches past this service into runner.py internals.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.config import load_config
from app.domain.enums import PipelineState, STAGE_ORDER
from app.errors import ConfigurationError
from app.ffmpeg import find_ffmpeg, probe_media
from app.orchestration import manifest as v2manifest
from app.orchestration.ledger import QuotaLedger
from app.orchestration.quota import (
    DEFAULT_TTS_MODEL,
    FALLBACK_TTS_MODEL,
    QuotaPlanner,
)
from app.orchestration.runner import (
    default_studio_context,
    load_project,
    prune_stages,
    resolve_voice,
    run_studio_job,
    save_project,
    StudioContext,
)
from app.util.process_manager import CancellationToken, JobCancelledError, SubprocessManager

logger = logging.getLogger("app.studio.application")


@dataclass
class StudioJobRequest:
    input_path: Path | str
    output_path: Path | str | None = None
    job_dir: Path | str | None = None
    job_id: str | None = None
    voice: str = "fa-narrator-01"
    gender: str = "auto"
    context: str = "auto"
    vocal_removal: str = "auto"
    mute_speech: bool = False
    tts_strategy: str = "balanced"
    bed_db: float = -28.0
    dialogue_db: float = 4.0
    resume: bool = False
    force_stage: str | None = None
    translation_model: str | None = None
    transcribe_model: str | None = None
    tts_model: str | None = None
    repair_model: str | None = None
    api_keys: list[str] | str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["input_path"] = str(self.input_path)
        d["output_path"] = str(self.output_path) if self.output_path else None
        d["job_dir"] = str(self.job_dir) if self.job_dir else None
        return d


class StudioApplication:
    """Core application-service mediating all dubbing jobs."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        config: Any | None = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path(".dub")
        self.loop = loop
        self.config = config or load_config()
        self._active_tasks: dict[str, Any] = {}
        self._cancel_tokens: dict[str, CancellationToken] = {}
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []
        v2manifest.add_stage_listener(self._on_manifest_stage_transition)

    def _on_manifest_stage_transition(
        self, job_dir: Path, stage: str, manifest: v2manifest.JobManifest
    ) -> None:
        job_id = manifest.job_id
        is_failure = (stage == "FAILED")
        data = {
            "event": "stage_failed" if is_failure else "stage_completed",
            "job_id": job_id,
            "stage": stage if not is_failure else manifest.failed_stage,
            "status": manifest.status,
            "completed_stages": list(manifest.completed_stages),
            "failed_stage": manifest.failed_stage,
            "error": manifest.error,
            "artifacts": dict(manifest.stage_artifacts.get(stage, {})),
            "timestamp": time.time(),
        }
        self.emit_event(job_id, data)

    def subscribe_events(self, job_id: str) -> queue.Queue[dict[str, Any]]:
        """Subscribe to live events for job_id, returning a thread-safe Queue."""
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=200)

        def _on_event(jid: str, event_data: dict[str, Any]) -> None:
            if jid == job_id or jid == "*":
                try:
                    q.put_nowait(event_data)
                except queue.Full:
                    pass

        setattr(q, "_listener", _on_event)
        self.add_event_listener(_on_event)
        return q

    def unsubscribe_events(self, job_id: str, q: Any) -> None:
        """Unsubscribe and detach queue from event listeners."""
        listener = getattr(q, "_listener", None)
        if listener:
            self.remove_event_listener(listener)

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def add_event_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_event_listener(self, listener: Callable[[str, dict[str, Any]], None]) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def emit_event(self, job_id: str, data: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                listener(job_id, data)
            except Exception as exc:
                logger.debug("Error in event listener: %s", exc)

    def resolve_media_artifact(
        self, job_id: str, artifact_key: str, base_dir: Path | None = None
    ) -> Path:
        """Resolve a media artifact key or path safely within job_dir, preventing path traversal."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} not found")

        manifest = v2manifest.load_manifest(job_dir)

        # 1. Canonical shortcuts
        rel_path: str | None = None
        key_clean = artifact_key.strip("/")
        if key_clean in ("final", "rendered", "video"):
            rel_path = manifest.artifacts.get("final", "output/final.mp4")
        elif key_clean in ("source", "audio"):
            rel_path = manifest.artifacts.get("audio", "source/audio.wav")
        elif key_clean in ("mixed", "mix"):
            rel_path = manifest.artifacts.get("mixed", "mix/mixed.wav")
        elif key_clean.startswith("segment:"):
            seg_id = key_clean.split(":", 1)[1]
            candidates = [
                f"mix/fitted/{seg_id}.fitted.wav",
                f"alignment/segments/{seg_id}.wav",
            ]
            for cand in candidates:
                if (job_dir / cand).is_file():
                    rel_path = cand
                    break
        elif key_clean in manifest.artifacts:
            rel_path = manifest.artifacts[key_clean]
        else:
            # Check stage_artifacts maps
            for stage_map in manifest.stage_artifacts.values():
                if key_clean in stage_map:
                    rel_path = stage_map[key_clean]
                    break
            if not rel_path:
                rel_path = key_clean

        target = (job_dir / rel_path).resolve()
        # Security: strictly prevent path traversal outside job_dir
        if not target.is_relative_to(job_dir.resolve()):
            raise PermissionError(f"Access denied: path escapes job directory: {artifact_key}")
        if not target.is_file():
            raise FileNotFoundError(f"Media artifact not found: {artifact_key} (resolved to {rel_path})")
        return target

    def get_job_dir(self, job_id: str, base_dir: Path | None = None) -> Path:
        base = base_dir or self.base_dir
        candidate = v2manifest.job_dir_for(base, job_id)
        if (candidate / "manifest.json").exists():
            return candidate
        # Search additional locations for existing jobs
        for p in Path(".").glob("*.job/jobs/" + job_id):
            if (p / "manifest.json").exists():
                return p
        if Path("videos").exists():
            for p in Path("videos").glob("*.job/jobs/" + job_id):
                if (p / "manifest.json").exists():
                    return p
        return candidate

    def list_jobs(self) -> list[dict[str, Any]]:
        """List all known jobs by reading disk manifests."""
        search_dirs = [self.base_dir / "jobs"]
        if self.base_dir == Path(".dub"):
            for p in Path(".").glob("*.job/jobs"):
                if p.is_dir():
                    search_dirs.append(p)
            if Path("videos").exists():
                for p in Path("videos").glob("*.job/jobs"):
                    if p.is_dir():
                        search_dirs.append(p)

        seen_jobs = set()
        results: list[dict[str, Any]] = []
        for sdir in search_dirs:
            if not sdir.exists():
                continue
            for child in sdir.iterdir():
                if child.is_dir() and (child / "manifest.json").exists() and child.name not in seen_jobs:
                    try:
                        seen_jobs.add(child.name)
                        status = self.get_status(child.name, base_dir=sdir.parent)
                        results.append(status)
                    except Exception as exc:
                        logger.warning("Error reading job status for %s: %s", child.name, exc)
        results.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        return results

    def get_status(self, job_id: str, base_dir: Path | None = None) -> dict[str, Any]:
        """Read and return full status snapshot of a job, verifying artifacts defensively."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} not found in {job_dir.parent}")

        manifest = v2manifest.load_manifest(job_dir)

        # Defensively verify stage completion against on-disk files
        verified_stages: list[str] = []
        for stage in manifest.completed_stages:
            if v2manifest.is_stage_complete(job_dir, stage):
                verified_stages.append(stage)

        # Check in-memory task running status
        task = self._active_tasks.get(job_id)
        is_running = False
        if task is not None:
            if hasattr(task, "done"):
                is_running = not task.done()

        # Defensively verify registered artifacts
        verified_artifacts: dict[str, str] = {}
        for key, rel in manifest.artifacts.items():
            p = job_dir / rel
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                verified_artifacts[key] = rel

        final_mp4 = job_dir / "output" / "final.mp4"
        has_final = final_mp4.is_file() and final_mp4.stat().st_size > 0
        if has_final:
            verified_artifacts["final"] = "output/final.mp4"

        source_audio = job_dir / "source" / "audio.wav"
        if source_audio.is_file() and source_audio.stat().st_size > 0:
            verified_artifacts["source_audio"] = "source/audio.wav"

        project = load_project(job_dir)
        segment_count = len(project.segments) if project else 0

        # Build list of all stages with their current state
        stage_states: list[dict[str, Any]] = []
        for stage_enum in STAGE_ORDER:
            name = stage_enum.value
            is_complete = name in verified_stages
            is_failed = manifest.failed_stage == name
            stage_states.append({
                "name": name,
                "completed": is_complete,
                "failed": is_failed,
            })

        return {
            "job_id": manifest.job_id,
            "status": manifest.status,
            "is_running": is_running,
            "completed_stages": verified_stages,
            "all_stages": stage_states,
            "failed_stage": manifest.failed_stage,
            "error": manifest.error,
            "input_path": manifest.input_path,
            "source_language": manifest.source_language,
            "target_language": manifest.target_language,
            "source_duration_ms": manifest.source_duration_ms,
            "models": manifest.models,
            "artifacts": verified_artifacts,
            "segment_count": segment_count,
            "created_at": manifest.created_at,
            "updated_at": manifest.updated_at,
        }

    def get_segments(self, job_id: str, base_dir: Path | None = None) -> list[dict[str, Any]]:
        """Get per-segment transcript and alignment details."""
        job_dir = self.get_job_dir(job_id, base_dir)
        project = load_project(job_dir)
        if not project:
            return []

        timing_map: dict[str, Any] = {}
        timing_file = job_dir / "mix" / "segment-timing.json"
        if timing_file.exists():
            try:
                timings = json.loads(timing_file.read_text(encoding="utf-8"))
                for t in timings:
                    timing_map[t.get("segment_id")] = t
            except Exception as exc:
                logger.debug("Failed reading segment-timing.json: %s", exc)

        segments_data: list[dict[str, Any]] = []
        for s in project.segments:
            seg_wav = job_dir / "alignment" / "segments" / f"{s.id}.wav"
            has_audio = seg_wav.is_file() and seg_wav.stat().st_size > 44
            seg_info = {
                "id": s.id,
                "start_ms": s.start_ms,
                "end_ms": s.end_ms,
                "source_duration_ms": s.source_duration_ms,
                "source_text": s.source_text,
                "target_text": s.target_text or "",
                "status": s.status.value if hasattr(s.status, "value") else str(s.status),
                "target_audio_duration_ms": s.target_audio_duration_ms,
                "timing": timing_map.get(s.id),
                "has_audio": has_audio,
            }
            segments_data.append(seg_info)
        return segments_data

    def update_segment_text(
        self, job_id: str, segment_id: str, target_text: str, base_dir: Path | None = None
    ) -> bool:
        """Update target translation text for a segment and persist to project.json & translation.json."""
        job_dir = self.get_job_dir(job_id, base_dir)
        project = load_project(job_dir)
        if not project:
            raise FileNotFoundError(f"Project for job {job_id} not found")

        from app.domain.enums import SegmentStatus

        updated = False
        for s in project.segments:
            if s.id == segment_id:
                s.target_text = target_text
                s.status = SegmentStatus.TRANSLATED
                updated = True
                break

        if not updated:
            return False

        save_project(job_dir, project)

        tr_file = job_dir / "translation" / "translation.json"
        if tr_file.exists():
            try:
                data = json.loads(tr_file.read_text(encoding="utf-8"))
                for item in data.get("segments", []):
                    if item.get("id") == segment_id:
                        item["target"] = target_text
                tr_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception as exc:
                logger.warning("Failed to update translation.json: %s", exc)

        # Invalidate downstream stages if TTS/mixing has already run so audio never goes silently stale
        manifest_file = job_dir / "manifest.json"
        if manifest_file.exists():
            manifest = v2manifest.load_manifest(job_dir)
            downstream_stages = {"TTS_PARTIAL", "ALIGNED", "TIMED", "MIXED", "RENDERED", "COMPLETED"}
            if any(st in manifest.completed_stages for st in downstream_stages):
                prune_stages(manifest, "TTS_PARTIAL")
                v2manifest.save_manifest(job_dir, manifest)
                logger.info("Pruned stages from TTS_PARTIAL onwards for job %s due to segment %s edit", job_id, segment_id)
                self.emit_event(job_id, {
                    "type": "stages_invalidated",
                    "job_id": job_id,
                    "from_stage": "TTS_PARTIAL",
                    "reason": f"Segment {segment_id} text was modified",
                })

        self.emit_event(job_id, {
            "type": "segment_updated",
            "job_id": job_id,
            "segment_id": segment_id,
            "target_text": target_text,
        })
        return True

    def inspect_media(self, input_path: Path | str) -> dict[str, Any]:
        """Inspect media file and evaluate quota requirements + warnings before starting."""
        p = Path(input_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Input file not found: {p}")

        info = probe_media(p)

        ledger = QuotaLedger.load()
        rem = {DEFAULT_TTS_MODEL: ledger.remaining_for(DEFAULT_TTS_MODEL)}
        qplan = QuotaPlanner().plan(info.duration_seconds, remaining=rem)

        quota_warning = None
        if qplan.fallback_tts_chunks > 0:
            quota_warning = (
                f"{qplan.fallback_tts_chunks} of {qplan.primary_tts_chunks + qplan.fallback_tts_chunks} "
                f"TTS chunks will use fallback model {FALLBACK_TTS_MODEL} due to daily quota limit. "
                f"Expect an audible voice/prosody shift mid-video."
            )

        return {
            "path": str(p),
            "filename": p.name,
            "duration_seconds": round(info.duration_seconds, 2),
            "has_video": info.has_video,
            "has_audio": info.has_audio,
            "video_codec": info.video_codec,
            "audio_codec": info.audio_codec,
            "quota_plan": {
                "source_stt_requests": qplan.source_stt_requests,
                "translation_requests": qplan.translation_requests,
                "primary_tts_chunks": qplan.primary_tts_chunks,
                "fallback_tts_chunks": qplan.fallback_tts_chunks,
                "estimated_api_calls": qplan.estimated_api_calls,
                "warning": quota_warning,
            },
        }

    def _build_context(self, req: StudioJobRequest) -> tuple[Path, str, StudioContext]:
        input_path = Path(req.input_path).resolve()
        if not input_path.exists():
            raise FileNotFoundError(f"Input file not found: {input_path}")

        clean_stem = re.sub(r'[<>:"/\\|?*]', "_", input_path.stem).strip() or "job"
        job_id = req.job_id or clean_stem
        base_dir = Path(req.job_dir).resolve() if req.job_dir else self.base_dir.resolve()
        output_path = Path(req.output_path).resolve() if req.output_path else (input_path.parent / f"{input_path.stem}_dubbed.mp4")

        voice = resolve_voice(req.voice, gender=req.gender)
        ffmpeg_path = find_ffmpeg()
        active_keys = req.api_keys if req.api_keys else self.config.google_api_keys

        cancel_token = CancellationToken()
        self._cancel_tokens[job_id] = cancel_token

        ctx = default_studio_context(
            api_key=active_keys,
            input_path=input_path,
            source_language=self.config.source_language,
            target_language=self.config.target_language,
            voice=voice,
            gender=req.gender,
            context=req.context or self.config.context,
            vocal_removal=req.vocal_removal or self.config.vocal_removal,
            mute_speech=req.mute_speech or self.config.mute_speech,
            tts_strategy=req.tts_strategy,
            ffmpeg_path=ffmpeg_path,
            audio_bitrate=self.config.output_audio_bitrate,
            bed_db=req.bed_db if req.bed_db is not None else getattr(self.config, "bed_db", -28.0),
            dialogue_db=req.dialogue_db if req.dialogue_db is not None else getattr(self.config, "dialogue_db", 4.0),
            final_destination=output_path,
            force_stage=req.force_stage.upper() if req.force_stage else None,
            translation_model=req.translation_model or self.config.translation_model,
            translation_fallbacks=self.config.translation_fallbacks,
            transcribe_model=req.transcribe_model or self.config.transcribe_model,
            transcribe_fallbacks=self.config.transcribe_fallbacks,
            tts_model=req.tts_model or self.config.tts_model,
            tts_fallbacks=self.config.tts_fallbacks,
            repair_model=req.repair_model or self.config.repair_model,
            repair_fallbacks=self.config.repair_fallbacks,
            cancel_token=cancel_token,
            job_id=job_id,
        )
        return base_dir, job_id, ctx

    def start_job(self, req: StudioJobRequest) -> dict[str, Any]:
        """Start a job asynchronously in the background. Returns current status."""
        base_dir, job_id, ctx = self._build_context(req)

        # Check if already running
        existing = self._active_tasks.get(job_id)
        if existing and not existing.done():
            raise ConfigurationError(f"Job {job_id} is already currently running")

        coro = self._run_job_wrapper(base_dir, job_id, ctx, resume=req.resume)

        if self.loop is None:
            raise RuntimeError("Event loop not set on StudioApplication. Call set_loop() first.")

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop == self.loop:
            task = self.loop.create_task(coro)
        else:
            task = asyncio.run_coroutine_threadsafe(coro, self.loop)

        self._active_tasks[job_id] = task
        logger.info("Job %s started in background task", job_id)

        # Allow initial manifest creation
        time.sleep(0.05)
        return self.get_status(job_id, base_dir)

    def resume_job(self, job_id: str, force_stage: str | None = None, base_dir: Path | None = None) -> dict[str, Any]:
        """Resume an existing job, optionally forcing re-run from a specific stage."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")

        manifest = v2manifest.load_manifest(job_dir)
        req = StudioJobRequest(
            input_path=manifest.input_path,
            job_id=job_id,
            job_dir=job_dir.parent.parent,
            resume=True,
            force_stage=force_stage,
        )
        return self.start_job(req)

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a running job cooperatively, terminating all active child processes."""
        token = self._cancel_tokens.get(job_id)
        task = self._active_tasks.get(job_id)
        if not token and not task:
            try:
                job_dir = self.get_job_dir(job_id)
                if not (job_dir / "manifest.json").exists():
                    return False
            except Exception:
                return False

        if token:
            token.cancel()

        killed_procs = SubprocessManager.terminate_job(job_id)

        if task and hasattr(task, "cancel"):
            task.cancel()

        try:
            job_dir = self.get_job_dir(job_id)
            if (job_dir / "manifest.json").exists():
                manifest = v2manifest.load_manifest(job_dir)
                if manifest.status != "COMPLETED":
                    manifest.status = "CANCELLED"
                    manifest.error = "Cancelled by user"
                    v2manifest.save_manifest(job_dir, manifest)
                    v2manifest._notify_stage_listeners(job_dir, "CANCELLED", manifest)
        except Exception as exc:
            logger.warning("Error marking manifest cancelled for %s: %s", job_id, exc)

        self.emit_event(
            job_id,
            {
                "event": "stage_failed",
                "type": "job_cancelled",
                "job_id": job_id,
                "status": "CANCELLED",
                "error": "Cancelled by user",
                "terminated_processes": killed_procs,
            },
        )
        logger.info("Job %s cancelled (terminated %d subprocesses)", job_id, killed_procs)
        return True

    async def run_job_async(self, req: StudioJobRequest) -> Path:
        """Run job as an awaitable coroutine to completion (returns final video path)."""
        base_dir, job_id, ctx = self._build_context(req)
        return await self._run_job_wrapper(base_dir, job_id, ctx, resume=req.resume)

    def run_job_sync(self, req: StudioJobRequest) -> Path:
        """Run job synchronously to completion (for CLI use)."""
        return asyncio.run(self.run_job_async(req))

    async def _run_job_wrapper(
        self, base_dir: Path, job_id: str, ctx: StudioContext, resume: bool
    ) -> Path:
        self.emit_event(job_id, {"type": "job_started", "job_id": job_id})
        try:
            final = await run_studio_job(base_dir, job_id, ctx, resume=resume)
            self.emit_event(job_id, {"type": "job_completed", "job_id": job_id, "final": str(final)})
            return final
        except asyncio.CancelledError:
            self.emit_event(job_id, {"type": "job_cancelled", "job_id": job_id})
            logger.info("Job %s cancelled", job_id)
            raise
        except Exception as exc:
            self.emit_event(job_id, {"type": "job_failed", "job_id": job_id, "error": str(exc)})
            logger.exception("Job %s failed: %s", job_id, exc)
            raise
        finally:
            self._active_tasks.pop(job_id, None)
            self._cancel_tokens.pop(job_id, None)
            SubprocessManager.terminate_job(job_id)
