"""StudioApplication service layer for Luvio.

Serves as the single seam between the CLI, the Web Studio UI, and the V2 Orchestrator.
Neither the CLI nor the Web Studio reaches past this service into runner.py internals.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import shutil
import stat
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.orchestration.validator import ValidationReport

from app.config import SETTABLE_FIELDS, load_config
from app.domain.enums import STAGE_ORDER, PipelineState
from app.errors import ConfigurationError, to_failure_dict
from app.ffmpeg import find_ffmpeg, probe_media
from app.media.download import DEFAULT_DOWNLOAD_TIMEOUT
from app.orchestration import manifest as v2manifest
from app.orchestration.ledger import QuotaLedger
from app.orchestration.quota import (
    DEFAULT_TTS_MODEL,
    FALLBACK_TTS_MODEL,
    QuotaPlanner,
)
from app.orchestration.rerun import (
    RERUNNABLE_PARAMS,  # noqa: F401  # re-exported for app.studio.server
    RerunPlan,
    invalidate_stage_artifacts,
    kept_artifact_paths,
    manifest_params,
    plan_rerun,
    reset_project_derived,
    stage_artifact_paths,
)
from app.orchestration.runner import (
    StudioContext,
    default_studio_context,
    load_project,
    prune_stages,
    resolve_voice,
    run_studio_job,
    save_project,
)
from app.util.process_manager import CancellationToken, SubprocessManager
from app.voice import get_voice_catalog, is_generic_voice_request

logger = logging.getLogger("app.studio.application")


@dataclass
class StudioJobRequest:
    input_path: Path | str | None = None
    output_path: Path | str | None = None
    source_url: str | None = None
    job_dir: Path | str | None = None
    job_id: str | None = None
    source_language: str = "auto"
    target_language: str = "fa"
    pipeline_mode: str = "regular"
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
    gemini_model: str | None = None
    translation_model: str | None = None
    transcribe_model: str | None = None
    tts_model: str | None = None
    repair_model: str | None = None
    api_keys: list[str] | str | None = None
    cookies_path: Path | str | None = None
    cookies_from_browser: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["input_path"] = str(self.input_path) if self.input_path is not None else None
        d["source_url"] = self.source_url
        d["output_path"] = str(self.output_path) if self.output_path else None
        d["job_dir"] = str(self.job_dir) if self.job_dir else None
        d["cookies_path"] = str(self.cookies_path) if self.cookies_path else None
        d["cookies_from_browser"] = self.cookies_from_browser
        return d


def sanitize_job_id(raw: str | None) -> str:
    """Turn a user-supplied job title into a safe directory name.

    The Studio lets people name a job, and the name becomes a directory under
    ``<base>/jobs``. Never trust it: strip path separators and traversal, drop
    characters the filesystem rejects, and bound the length.
    """
    name = Path(str(raw or "")).name.strip()
    # Belt-and-braces: a name that still contains separators or traversal.
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    name = re.sub(r"\s+", "_", name)
    if not name or set(name) <= {".", "_"}:
        raise ConfigurationError(f"Invalid job name: {raw!r}")
    if len(name) > 96:
        name = name[:96].rstrip(" ._")
    return name


class StudioApplication:
    """Core application-service mediating all dubbing jobs."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        config: Any | None = None,
        downloader_runner: Any | None = None,
        require_api_key: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir else Path(".dub")
        self.loop = loop
        self._require_api_key = require_api_key
        self.config = config or load_config(require_api_key=require_api_key)
        self.downloader_runner = downloader_runner
        self._config_lock = threading.Lock()
        self._active_tasks: dict[str, Any] = {}
        self._cancel_tokens: dict[str, CancellationToken] = {}
        self._listeners: list[Callable[[str, dict[str, Any]], None]] = []
        v2manifest.add_stage_listener(self._on_manifest_stage_transition)

    def close(self) -> None:
        """Release resources and unregister global manifest stage listener."""
        v2manifest.remove_stage_listener(self._on_manifest_stage_transition)

    def shutdown(self) -> None:
        """Alias for close()."""
        self.close()

    def __enter__(self) -> StudioApplication:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def download_source(
        self,
        url: str,
        target_path: Path | str,
        *,
        job_id: str | None = None,
        cancel_token: CancellationToken | None = None,
        timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
        runner: Any | None = None,
    ) -> Path:
        """Download source video from URL using app.media.download.download_media_url."""
        from app.media.download import download_media_url

        effective_timeout = timeout if timeout is not None else DEFAULT_DOWNLOAD_TIMEOUT
        return download_media_url(
            url=url,
            target_dir_or_path=target_path,
            job_id=job_id,
            cancel_token=cancel_token,
            timeout=effective_timeout,
            runner=runner or self.downloader_runner,
        )

    @staticmethod
    def pick_file_dialog_detailed(timeout: int = 120) -> tuple[str | None, str | None]:
        """Open native OS file picker in a helper subprocess (delegates to app.studio.dialog)."""
        from app.studio.dialog import pick_file_dialog_detailed

        return pick_file_dialog_detailed(timeout=timeout)

    @staticmethod
    def pick_file_dialog() -> str | None:
        """Open native OS file picker via Tkinter in a helper subprocess."""
        from app.studio.dialog import pick_file_dialog

        return pick_file_dialog()

    @staticmethod
    def scrub_text(text: str) -> str:
        """Scrub sensitive URLs and tokens from text."""
        from app.media.download import scrub_text

        return scrub_text(text)

    def _on_manifest_stage_transition(self, job_dir: Path, stage: str, manifest: v2manifest.JobManifest) -> None:
        job_id = manifest.job_id
        is_failure = stage == "FAILED"
        is_paused = stage == "PAUSED" or manifest.status == "PAUSED"
        event_name = "stage_paused" if is_paused else ("stage_failed" if is_failure else "stage_completed")
        data = {
            "event": event_name,
            "job_id": job_id,
            "stage": stage if (not is_failure and not is_paused) else manifest.failed_stage,
            "status": manifest.status,
            "completed_stages": list(manifest.completed_stages),
            "skipped_stages": list(getattr(manifest, "skipped_stages", []) or []),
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

    _VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"})
    _AUDIO_EXTENSIONS: frozenset[str] = frozenset({".wav", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma"})

    def resolve_media_artifact(self, job_id: str, artifact_key: str, base_dir: Path | None = None) -> Path:
        """Resolve a media artifact key or path safely within job_dir, preventing path traversal."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} not found")

        manifest = v2manifest.load_manifest(job_dir)

        # 1. Canonical shortcuts
        rel_path: str | None = None
        key_clean = artifact_key.strip("/")
        if key_clean == "thumbnail":
            return self._ensure_job_thumbnail(job_id, job_dir, manifest)
        if key_clean == "source_video":
            input_path = getattr(manifest, "input_path", "") or ""
            if not input_path:
                raise FileNotFoundError(f"Source media not recorded for job {job_id}")
            target = Path(input_path).resolve()
            if target.suffix.lower() not in (self._VIDEO_EXTENSIONS | self._AUDIO_EXTENSIONS):
                raise PermissionError(f"Access denied: unsupported source media type: {target.suffix}")
            if not target.is_file():
                raise FileNotFoundError(f"Source media not found: {target.name}")
            return target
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

    def _ensure_job_thumbnail(self, job_id: str, job_dir: Path, manifest: Any) -> Path:
        """Return a cached JPEG thumbnail for the job's input video (or final video fallback)."""
        thumb_dir = job_dir / "source"
        thumb_path = thumb_dir / "thumbnail.jpg"
        if thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path

        video_path: Path | None = None
        input_path = getattr(manifest, "input_path", "") or ""
        if input_path:
            cand = Path(input_path).resolve()
            if cand.suffix.lower() in self._VIDEO_EXTENSIONS and cand.is_file() and cand.stat().st_size > 0:
                video_path = cand
        if video_path is None:
            final_rel = manifest.artifacts.get("final", "output/final.mp4")
            cand = (job_dir / final_rel).resolve()
            if cand.is_relative_to(job_dir.resolve()) and cand.is_file() and cand.stat().st_size > 0:
                video_path = cand
        if video_path is None:
            raise FileNotFoundError(f"No video source available to generate thumbnail for job {job_id}")

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg not available to generate thumbnail")

        thumb_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = thumb_dir / f".thumbnail.{os.getpid()}.{time.time_ns()}.jpg"
        try:
            for seek_s in ("0.5", "0"):
                cmd = [
                    str(ffmpeg),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    seek_s,
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=320:-2",
                    "-q:v",
                    "4",
                    str(tmp_path),
                ]
                proc = SubprocessManager.run_tracked(cmd, job_id=job_id, timeout=15)
                if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, thumb_path)
                    return thumb_path
            raise FileNotFoundError(f"Failed to extract thumbnail frame for job {job_id}")
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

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

    def validate_job(self, job_id: str) -> ValidationReport:
        """Read-only integrity check. Delegates to app.orchestration.validator."""
        from app.orchestration.validator import validate_job_dir

        return validate_job_dir(self.base_dir / "jobs" / job_id)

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
        skipped_stages = list(getattr(manifest, "skipped_stages", []) or [])
        stage_states: list[dict[str, Any]] = []
        for stage_enum in STAGE_ORDER:
            name = stage_enum.value
            is_complete = name in verified_stages
            is_skipped = name in skipped_stages
            is_failed = manifest.failed_stage == name
            stage_states.append(
                {
                    "name": name,
                    "completed": is_complete,
                    "skipped": is_skipped,
                    "failed": is_failed,
                }
            )

        input_path_str = str(getattr(manifest, "input_path", "") or "")
        input_path_obj = Path(input_path_str) if input_path_str else None
        input_ext = input_path_obj.suffix.lower() if input_path_obj else ""
        has_source_file = bool(
            input_path_obj
            and input_ext in (self._VIDEO_EXTENSIONS | self._AUDIO_EXTENSIONS)
            and input_path_obj.is_file()
            and input_path_obj.stat().st_size > 0
        )
        source_is_video = input_ext in self._VIDEO_EXTENSIONS
        has_source_video = has_source_file and source_is_video

        rec_params = manifest_params(manifest)
        pipeline_mode = str(rec_params.get("pipeline_mode") or "regular").strip().lower()
        return {
            "job_id": manifest.job_id,
            "status": manifest.status,
            "pipeline_mode": pipeline_mode,
            "is_running": is_running,
            "completed_stages": verified_stages,
            "skipped_stages": skipped_stages,
            "mode_meta": dict(getattr(manifest, "mode_meta", {}) or {}),
            "all_stages": stage_states,
            "failed_stage": manifest.failed_stage,
            "error": manifest.error,
            "failure": manifest.failure,
            "input_path": manifest.input_path,
            "output_path": getattr(manifest, "output_path", ""),
            "has_source_media": has_source_file,
            "has_source_video": has_source_video,
            "source_is_video": source_is_video,
            "source_media_name": input_path_obj.name if (input_path_obj and input_path_str) else "",
            "source_language": manifest.source_language,
            "target_language": manifest.target_language,
            "source_duration_ms": manifest.source_duration_ms,
            "models": manifest.models,
            "params": rec_params,
            "artifacts": verified_artifacts,
            "segment_count": segment_count,
            "created_at": manifest.created_at,
            "updated_at": manifest.updated_at,
        }

    def get_segments(self, job_id: str, base_dir: Path | None = None) -> list[dict[str, Any]]:
        """Get per-segment transcript and alignment details enriched with chunk and timing data."""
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

        manifest = None
        manifest_file = job_dir / "manifest.json"
        if manifest_file.exists():
            try:
                manifest = v2manifest.load_manifest(job_dir)
            except Exception:
                manifest = None

        overrides_by_seg: dict[str, Any] = {}
        if manifest and hasattr(manifest, "manual_overrides"):
            for ov in manifest.manual_overrides:
                if ov.get("stage") == "ALIGNED":
                    overrides_by_seg[ov.get("segment_id")] = ov

        error_conf_by_seg: dict[str, float] = {}
        if manifest and manifest.error:
            for match in re.finditer(r"(\w+)\((\d+\.\d+)\)", manifest.error):
                try:
                    error_conf_by_seg[match.group(1)] = float(match.group(2))
                except ValueError:
                    pass

        from app.tts.chunking import plan_chunks

        chunks = plan_chunks(project.segments)
        chunk_map: dict[str, tuple[str, int]] = {}
        for c in chunks:
            for sid in c.segments:
                chunk_map[sid] = (c.chunk_id, len(c.segments))

        segments_data: list[dict[str, Any]] = []
        for s in project.segments:
            seg_wav = job_dir / "alignment" / "segments" / f"{s.id}.wav"
            has_audio = seg_wav.is_file() and seg_wav.stat().st_size > 44
            cid, c_count = chunk_map.get(s.id, ("unknown", 1))

            conf = getattr(s, "alignment_confidence", None)
            if conf is None:
                conf = error_conf_by_seg.get(s.id)

            raw_timing = timing_map.get(s.id)
            timing_outcome = None
            if raw_timing:
                action = raw_timing.get("action", "fit")
                ratio = raw_timing.get("forced_ratio")
                if ratio is None and action == "atempo":
                    src = raw_timing.get("source_ms", 0)
                    tgt = raw_timing.get("target_ms", 0)
                    ratio = (tgt / src) if src > 0 else 1.0
                timing_outcome = {
                    "action": action,
                    "ratio": round(ratio, 3) if ratio is not None else None,
                    "source_ms": raw_timing.get("source_ms"),
                    "target_ms": raw_timing.get("target_ms"),
                }

            seg_info = {
                "id": s.id,
                "start_ms": s.start_ms,
                "end_ms": s.end_ms,
                "source_duration_ms": s.source_duration_ms,
                "source_text": s.source_text,
                "target_text": s.target_text or "",
                "status": s.status.value if hasattr(s.status, "value") else str(s.status),
                "target_audio_start_ms": getattr(s, "target_audio_start_ms", None),
                "target_audio_end_ms": getattr(s, "target_audio_end_ms", None),
                "target_audio_duration_ms": s.target_audio_duration_ms,
                "chunk_id": cid,
                "chunk_segment_count": c_count,
                "alignment_confidence": conf,
                "timing": raw_timing,
                "timing_outcome": timing_outcome,
                "manual_override": overrides_by_seg.get(s.id),
                "has_audio": has_audio,
            }
            segments_data.append(seg_info)
        return segments_data

    def get_segment_chunk_impact(self, job_id: str, segment_id: str, base_dir: Path | None = None) -> dict[str, Any]:
        """Compute the TTS chunk and quota impact of editing a segment."""
        job_dir = self.get_job_dir(job_id, base_dir)
        project = load_project(job_dir)
        if not project or not project.segments:
            return {
                "segment_id": segment_id,
                "chunk_id": "chunk-001",
                "segments": [segment_id],
                "segment_count": 1,
                "quota_cost": 1,
                "warning": "Editing this segment invalidates Chunk #chunk-001 (1 segments) and will consume 1 TTS quota call on resume.",
            }

        from app.tts.chunking import plan_chunks

        chunks = plan_chunks(project.segments)
        target_chunk = None
        for c in chunks:
            if segment_id in c.segments:
                target_chunk = c
                break

        if target_chunk:
            cid = target_chunk.chunk_id
            count = len(target_chunk.segments)
            return {
                "segment_id": segment_id,
                "chunk_id": cid,
                "segments": target_chunk.segments,
                "segment_count": count,
                "quota_cost": 1,
                "warning": (
                    f"Editing this segment invalidates Chunk #{cid} ({count} segments) "
                    f"and will consume 1 TTS quota call on resume."
                ),
            }

        return {
            "segment_id": segment_id,
            "chunk_id": "chunk-001",
            "segments": [segment_id],
            "segment_count": 1,
            "quota_cost": 1,
            "warning": "Editing this segment invalidates its TTS chunk and will consume 1 TTS quota call on resume.",
        }

    def update_segment_text(self, job_id: str, segment_id: str, target_text: str, base_dir: Path | None = None) -> bool:
        """Update target translation text for a segment, surgically invalidate its TTS chunk, and persist."""
        job_dir = self.get_job_dir(job_id, base_dir)
        project = load_project(job_dir)
        if not project:
            raise FileNotFoundError(f"Project for job {job_id} not found")

        from app.domain.enums import SegmentStatus
        from app.tts.chunking import plan_chunks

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

        # Invalidate ONLY the specific chunk covering this segment in tts/
        chunks = plan_chunks(project.segments)
        target_chunk = next((c for c in chunks if segment_id in c.segments), None)
        if target_chunk:
            tts_dir = job_dir / "tts"
            if tts_dir.is_dir():
                chunk_wav = tts_dir / f"{target_chunk.chunk_id}.wav"
                chunk_key = tts_dir / f"{target_chunk.chunk_id}.key"
                if chunk_wav.exists():
                    try:
                        chunk_wav.unlink()
                        logger.info("Invalidated chunk wav %s for segment %s", chunk_wav.name, segment_id)
                    except OSError as exc:
                        logger.warning("Could not delete chunk wav %s: %s", chunk_wav, exc)
                if chunk_key.exists():
                    try:
                        chunk_key.unlink()
                        logger.info("Invalidated chunk key %s for segment %s", chunk_key.name, segment_id)
                    except OSError as exc:
                        logger.warning("Could not delete chunk key %s: %s", chunk_key, exc)

        # Invalidate per-segment alignment audio if present
        seg_wav = job_dir / "alignment" / "segments" / f"{segment_id}.wav"
        if seg_wav.exists():
            try:
                seg_wav.unlink()
            except OSError:
                pass
        target_tr = job_dir / "alignment" / "target-transcript.json"
        if target_tr.exists():
            try:
                target_tr.unlink()
            except OSError:
                pass
        comb_wav = job_dir / "alignment" / "combined.wav"
        if comb_wav.exists():
            try:
                comb_wav.unlink()
            except OSError:
                pass

        # Invalidate downstream stages so pipeline progression triggers re-synthesis of the invalid chunk
        manifest_file = job_dir / "manifest.json"
        if manifest_file.exists():
            manifest = v2manifest.load_manifest(job_dir)
            downstream_stages = {"TTS_PARTIAL", "ALIGNED", "TIMED", "MIXED", "RENDERED", "COMPLETED"}
            if any(st in manifest.completed_stages for st in downstream_stages):
                prune_stages(manifest, "TTS_PARTIAL")
                v2manifest.save_manifest(job_dir, manifest)
                logger.info(
                    "Pruned stages from TTS_PARTIAL onwards for job %s due to segment %s edit (chunk %s)",
                    job_id,
                    segment_id,
                    target_chunk.chunk_id if target_chunk else "unknown",
                )
                self.emit_event(
                    job_id,
                    {
                        "type": "stages_invalidated",
                        "job_id": job_id,
                        "from_stage": "TTS_PARTIAL",
                        "reason": f"Segment {segment_id} text was modified",
                        "invalidated_chunk": target_chunk.chunk_id if target_chunk else None,
                    },
                )

        self.emit_event(
            job_id,
            {
                "type": "segment_updated",
                "job_id": job_id,
                "segment_id": segment_id,
                "target_text": target_text,
                "chunk_id": target_chunk.chunk_id if target_chunk else None,
            },
        )
        return True

    def override_alignment(
        self,
        job_id: str,
        segment_id: str,
        reason: str = "Manually approved in Studio",
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Record an explicit, durable manual override for a low-confidence alignment gate."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")

        project = load_project(job_dir)
        orig_conf = None
        if project:
            for s in project.segments:
                if s.id == segment_id:
                    orig_conf = getattr(s, "alignment_confidence", None)
                    break

        manifest = v2manifest.load_manifest(job_dir)
        if orig_conf is None and manifest.error:
            m = re.search(rf"{segment_id}\((\d+\.\d+)\)", manifest.error)
            if m:
                try:
                    orig_conf = float(m.group(1))
                except ValueError:
                    orig_conf = None

        record = v2manifest.add_manual_override(
            job_dir=job_dir,
            stage="ALIGNED",
            segment_id=segment_id,
            original_confidence=orig_conf,
            approved_by="user",
            reason=reason,
        )

        self.emit_event(
            job_id,
            {
                "type": "manual_override_added",
                "job_id": job_id,
                "override": record,
            },
        )
        logger.info(
            "Added manual override for job %s, segment %s (orig_conf: %s)",
            job_id,
            segment_id,
            orig_conf,
        )
        return record

    def regenerate_segment(self, job_id: str, segment_id: str, base_dir: Path | None = None) -> dict[str, Any]:
        """Invalidate TTS chunk and alignment artifacts for this segment to force re-synthesis and re-alignment."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")

        project = load_project(job_dir)
        target_chunk_id = None
        if project and project.segments:
            from app.tts.chunking import plan_chunks

            chunks = plan_chunks(project.segments)
            target_chunk = next((c for c in chunks if segment_id in c.segments), None)
            if target_chunk:
                target_chunk_id = target_chunk.chunk_id
                tts_dir = job_dir / "tts"
                if tts_dir.is_dir():
                    chunk_wav = tts_dir / f"{target_chunk.chunk_id}.wav"
                    chunk_key = tts_dir / f"{target_chunk.chunk_id}.key"
                    for f in (chunk_wav, chunk_key):
                        if f.exists():
                            try:
                                f.unlink()
                            except OSError as exc:
                                logger.warning("Could not delete chunk file %s: %s", f, exc)

        # Invalidate per-segment alignment audio & target transcript
        for p in [
            job_dir / "alignment" / "segments" / f"{segment_id}.wav",
            job_dir / "alignment" / "target-transcript.json",
            job_dir / "alignment" / "combined.wav",
        ]:
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

        # Prune manifest stages from TTS_PARTIAL onwards and reset failure state
        manifest = v2manifest.load_manifest(job_dir)
        prune_stages(manifest, "TTS_PARTIAL")
        if manifest.status in ("FAILED", "PAUSED"):
            manifest.status = manifest.completed_stages[-1] if manifest.completed_stages else "SOURCE_READY"
            manifest.error = None
            manifest.failed_stage = None

        # Remove any existing manual override for this segment so it gets cleanly aligned again
        if getattr(manifest, "manual_overrides", None):
            manifest.manual_overrides = [
                ov
                for ov in manifest.manual_overrides
                if not (ov.get("stage") == "ALIGNED" and ov.get("segment_id") == segment_id)
            ]

        v2manifest.save_manifest(job_dir, manifest)
        self.emit_event(
            job_id,
            {
                "type": "stages_invalidated",
                "job_id": job_id,
                "from_stage": "TTS_PARTIAL",
                "reason": f"Regenerate requested for segment {segment_id}",
                "invalidated_chunk": target_chunk_id,
            },
        )
        logger.info("Regenerate requested for job %s, segment %s (chunk %s)", job_id, segment_id, target_chunk_id)
        return {
            "ok": True,
            "job_id": job_id,
            "segment_id": segment_id,
            "chunk_id": target_chunk_id,
            "stage_reset_to": "TTS_PARTIAL",
        }

    def get_settings(self) -> dict[str, Any]:
        """Return the non-secret, user-editable slice of the active configuration.

        Secrets (Google API keys) and the legacy live-session knobs are
        deliberately excluded so the Settings screen can never display or
        overwrite them.
        """
        with self._config_lock:
            return self._get_settings_unlocked()

    def _get_settings_unlocked(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "models": {
                "transcribe": cfg.transcribe_model,
                "transcribe_fallbacks": list(cfg.transcribe_fallbacks),
                "translation": cfg.translation_model,
                "translation_fallbacks": list(cfg.translation_fallbacks),
                "tts": cfg.tts_model,
                "tts_fallbacks": list(cfg.tts_fallbacks),
                "repair": cfg.repair_model,
                "repair_fallbacks": list(cfg.repair_fallbacks),
            },
            "media": {
                "max_duration_seconds": cfg.max_duration_seconds,
                "chunk_ms": cfg.chunk_ms,
                "output_audio_bitrate": cfg.output_audio_bitrate,
                "subprocess_timeout": cfg.subprocess_timeout,
                "bed_db": cfg.bed_db,
                "dialogue_db": cfg.dialogue_db,
                "vocal_removal": cfg.vocal_removal,
                "mute_speech": cfg.mute_speech,
            },
            "defaults": {
                "source_language": cfg.source_language,
                "target_language": cfg.target_language,
                "default_voice": cfg.default_voice,
                "gender": cfg.gender,
                "context": cfg.context,
            },
            "ingestion": {
                "cookies_path": cfg.cookies_path,
                "cookies_from_browser": cfg.cookies_from_browser,
            },
            "system": {"log_level": cfg.log_level},
            "api_key": self._get_api_key_status_unlocked(),
            "editable_fields": sorted(SETTABLE_FIELDS.keys()),
        }

    def _get_api_key_status_unlocked(self) -> dict[str, Any]:
        """Return non-secret Google API key configuration status without locking."""
        from app.util.paths import get_default_env_path

        keys = getattr(self.config, "google_api_keys", ()) or ()
        pool_raw = os.environ.get("GOOGLE_API_KEYS", "").strip()
        pool_active = any(k.strip() for k in pool_raw.split(","))
        return {
            "configured": bool(keys),
            "key_count": len(keys),
            "pool_active": pool_active,
            "env_path": str(get_default_env_path()),
            "verification_status": "unverified",
        }

    def get_api_key_status(self) -> dict[str, Any]:
        """Return non-secret Google API key configuration status."""
        with self._config_lock:
            return self._get_api_key_status_unlocked()

    def set_google_api_key(self, api_key: str) -> dict[str, Any]:
        """Validate, persist, and immediately activate a Google API key.

        Validates the projected configuration before touching disk, persists
        before mutating in-memory or environment state, and serializes updates
        with ``update_settings()``. Never logs or returns the submitted key value.
        """
        from app.config import load_config, update_env_file, validate_google_api_key

        cleaned = validate_google_api_key(api_key)
        with self._config_lock:
            projected = {**os.environ, "GOOGLE_API_KEY": cleaned}
            candidate = load_config(projected, require_api_key=True)
            env_path = update_env_file({"GOOGLE_API_KEY": cleaned})

            # Activate immediately for subsequent jobs (each job builds its own key pool).
            self.config = candidate
            os.environ["GOOGLE_API_KEY"] = cleaned
            api_key_status = self._get_api_key_status_unlocked()

        logger.info("Google API key saved to %s (value redacted)", env_path)
        return {
            "saved": True,
            "requires_restart": False,
            "api_key": api_key_status,
            "env_path": str(env_path),
        }

    def list_voices(self) -> list[dict[str, Any]]:
        """Return available voice profiles with metadata and descriptions."""
        return get_voice_catalog()

    def update_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Validate, persist to .env, and apply a partial configuration update.

        Unknown keys are rejected so a malformed request cannot smuggle
        secrets into the file. Validation reuses :func:`load_config`, so the
        same rules that guard the CLI also guard the Settings screen.
        """
        from app.config import (
            SETTABLE_FIELDS,
            load_config,
            serialize_env_value,
            update_env_file,
        )

        unknown = sorted(set(updates) - set(SETTABLE_FIELDS))
        if unknown:
            raise ConfigurationError(f"Unknown or non-editable setting(s): {', '.join(unknown)}")
        if not updates:
            raise ConfigurationError("No settings supplied")

        # Project the proposed values over the live environment and re-validate
        # through the canonical loader before touching disk.
        overlay: dict[str, str] = {}
        for field, value in updates.items():
            overlay[SETTABLE_FIELDS[field]] = serialize_env_value(field, value)

        with self._config_lock:
            candidate = load_config({**os.environ, **overlay}, require_api_key=self._require_api_key)
            env_path = update_env_file(overlay)

            # Apply immediately so jobs started in this session pick up the change.
            self.config = candidate
            for key, value in overlay.items():
                os.environ[key] = value
            settings_snapshot = self._get_settings_unlocked()

        logger.info("Settings updated and persisted to %s: %s", env_path, sorted(overlay))
        return {
            "settings": settings_snapshot,
            "env_path": str(env_path),
            "changed": sorted(overlay),
        }

    def inspect_media(self, input_path: Path | str, *, pipeline_mode: str = "regular") -> dict[str, Any]:
        """Inspect media file and evaluate quota requirements + warnings before starting."""
        from app.orchestration.model_catalog import estimate_job_preflight

        p = Path(input_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Input file not found: {p}")

        info = probe_media(p)

        ledger = QuotaLedger.load()
        rem = {DEFAULT_TTS_MODEL: ledger.remaining_for(DEFAULT_TTS_MODEL)}
        qplan = QuotaPlanner().plan(info.duration_seconds, remaining=rem)
        preflight = estimate_job_preflight(info.duration_seconds, pipeline_mode=pipeline_mode)

        quota_warning = None
        if pipeline_mode == "regular" and qplan.fallback_tts_chunks > 0:
            quota_warning = (
                f"{qplan.fallback_tts_chunks} of {qplan.primary_tts_chunks + qplan.fallback_tts_chunks} "
                f"TTS chunks will use fallback model {FALLBACK_TTS_MODEL} due to daily quota limit. "
                f"Expect an audible voice/prosody shift mid-video."
            )
        elif preflight.get("warnings"):
            quota_warning = preflight["warnings"][0]

        return {
            "path": str(p),
            "filename": p.name,
            "duration_seconds": round(info.duration_seconds, 2),
            "has_video": info.has_video,
            "has_audio": info.has_audio,
            "video_codec": info.video_codec,
            "audio_codec": info.audio_codec,
            "preflight": preflight,
            "quota_plan": {
                "source_stt_requests": qplan.source_stt_requests,
                "translation_requests": qplan.translation_requests,
                "primary_tts_chunks": qplan.primary_tts_chunks,
                "fallback_tts_chunks": qplan.fallback_tts_chunks,
                "estimated_api_calls": preflight["estimated_api_calls"],
                "cost_tier": preflight["cost_tier"],
                "rpd_pressure": preflight["rpd_pressure"],
                "warning": quota_warning,
            },
        }

    def _build_context(self, req: StudioJobRequest) -> tuple[Path, str, StudioContext]:
        if not req.input_path and not req.source_url:
            raise ConfigurationError("StudioJobRequest must specify either 'input_path' or 'source_url'")
        if req.input_path and req.source_url:
            raise ConfigurationError("StudioJobRequest cannot specify both 'input_path' and 'source_url'")

        if req.source_url:
            from app.studio.ingest import prepare_source_url_job

            base_dir = Path(req.job_dir).resolve() if req.job_dir else self.base_dir.resolve()
            job_dir, job_id, norm_url, target_input, skip_dl = prepare_source_url_job(
                source_url=req.source_url,
                base_dir=base_dir,
                job_id=sanitize_job_id(req.job_id) if req.job_id else None,
                output_path=Path(req.output_path).resolve() if req.output_path else None,
                source_language=req.source_language or "auto",
                target_language=req.target_language or "fa",
                resume=req.resume,
            )
            req.source_url = None if skip_dl else norm_url
            input_path = target_input
            output_path = (
                Path(req.output_path).resolve()
                if req.output_path
                else (input_path.parent / f"{input_path.stem}_dubbed.mp4")
            )
        else:
            assert req.input_path is not None
            input_path = Path(req.input_path).resolve()
            if not input_path.exists():
                raise FileNotFoundError(f"Input file not found: {input_path}")

            clean_stem = re.sub(r'[<>:"/\\|?*]', "_", input_path.stem).strip() or "job"
            job_id = sanitize_job_id(req.job_id) if req.job_id else clean_stem
            base_dir = Path(req.job_dir).resolve() if req.job_dir else self.base_dir.resolve()
            output_path = (
                Path(req.output_path).resolve()
                if req.output_path
                else (input_path.parent / f"{input_path.stem}_dubbed.mp4")
            )

        voice = resolve_voice(req.voice, gender=req.gender)
        ffmpeg_path = find_ffmpeg()
        active_keys = req.api_keys if req.api_keys else self.config.google_api_keys
        if not active_keys:
            raise ConfigurationError(
                "Google API key is not configured. Open Settings and add your Google API key to create jobs."
            )

        cancel_token = CancellationToken()
        self._cancel_tokens[job_id] = cancel_token

        source_lang = req.source_language or self.config.source_language or "auto"
        target_lang = req.target_language or self.config.target_language or "fa"
        pipeline_mode = (
            (req.pipeline_mode or getattr(self.config, "pipeline_mode", "regular") or "regular").strip().lower()
        )
        if pipeline_mode not in ("regular", "live_segmented", "live_translate"):
            raise ConfigurationError(f"Invalid pipeline_mode: {pipeline_mode!r}")

        ctx = default_studio_context(
            api_key=active_keys,
            input_path=input_path,
            source_language=source_lang,
            target_language=target_lang,
            voice=voice,
            gender=req.gender,
            pipeline_mode=pipeline_mode,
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
            gemini_model=req.gemini_model or getattr(self.config, "gemini_model", None),
            live_translate_fallbacks=getattr(self.config, "live_translate_fallbacks", None),
            translation_model=req.translation_model or self.config.translation_model,
            translation_fallbacks=self.config.translation_fallbacks,
            transcribe_model=req.transcribe_model or self.config.transcribe_model,
            transcribe_fallbacks=self.config.transcribe_fallbacks,
            tts_model=(
                req.tts_model
                or (
                    getattr(self.config, "live_tts_model", self.config.tts_model)
                    if pipeline_mode == "live_segmented"
                    else self.config.tts_model
                )
            ),
            tts_fallbacks=(
                getattr(self.config, "live_tts_fallbacks", self.config.tts_fallbacks)
                if pipeline_mode == "live_segmented"
                else self.config.tts_fallbacks
            ),
            repair_model=req.repair_model or self.config.repair_model,
            repair_fallbacks=self.config.repair_fallbacks,
            cancel_token=cancel_token,
            job_id=job_id,
            # A named voice is a choice; only the narrator default defers to
            # gender detection and content classification.
            voice_pinned=not is_generic_voice_request(req.voice),
            voice_request=req.voice,
            cookies_path=str(req.cookies_path) if req.cookies_path else getattr(self.config, "cookies_path", None),
            cookies_from_browser=req.cookies_from_browser or getattr(self.config, "cookies_from_browser", None),
        )
        return base_dir, job_id, ctx

    def start_job(self, req: StudioJobRequest) -> dict[str, Any]:
        """Start a job asynchronously in the background. Returns current status."""
        base_dir, job_id, ctx = self._build_context(req)

        # Checked before the coroutine exists, so an unset loop does not leak an
        # un-awaited coroutine (and the warning that comes with it).
        if self.loop is None:
            raise RuntimeError("Event loop not set on StudioApplication. Call set_loop() first.")

        # Check if already running
        existing = self._active_tasks.get(job_id)
        if existing and not existing.done():
            raise ConfigurationError(f"Job {job_id} is already currently running")

        coro = self._run_job_wrapper(base_dir, job_id, ctx, resume=req.resume, source_url=req.source_url)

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

        # Wait for initial manifest creation. If the background task dies
        # first, surface its real error instead of a misleading "not found".
        deadline = time.time() + 10.0
        while True:
            try:
                return self.get_status(job_id, base_dir)
            except FileNotFoundError:
                exc: BaseException | None = None
                try:
                    if task.done():
                        exc = task.exception()
                except Exception as poll_exc:  # e.g. CancelledError from a cancelled task
                    exc = poll_exc
                if exc is not None:
                    raise RuntimeError(f"Job {job_id} failed to start: {exc}") from exc
                if time.time() >= deadline:
                    raise FileNotFoundError(f"Job {job_id} manifest was not created within 10s in {base_dir}")
                time.sleep(0.1)

    def resume_job(self, job_id: str, force_stage: str | None = None, base_dir: Path | None = None) -> dict[str, Any]:
        """Resume an existing job, optionally forcing re-run from a specific stage."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")

        manifest = v2manifest.load_manifest(job_dir)
        # If resuming a job that failed at ALIGNED stage due to low alignment confidence,
        # register manual overrides for the flagged segments so resuming continues past the gate.
        if manifest.status == "FAILED" and manifest.failed_stage == "ALIGNED" and manifest.error:
            matches = re.findall(r"([A-Za-z0-9_]+)\((\d+(?:\.\d+)?)\)", manifest.error)
            existing_overrides = {
                ov.get("segment_id") for ov in getattr(manifest, "manual_overrides", []) if ov.get("stage") == "ALIGNED"
            }
            for seg_id, conf_str in matches:
                if seg_id not in existing_overrides:
                    try:
                        c_val = float(conf_str)
                    except ValueError:
                        c_val = None
                    v2manifest.add_manual_override(
                        job_dir=job_dir,
                        stage="ALIGNED",
                        segment_id=seg_id,
                        original_confidence=c_val,
                        approved_by="user",
                        reason="Resumed job past alignment quality check",
                    )
            # Reload manifest to reflect recorded overrides
            manifest = v2manifest.load_manifest(job_dir)

        # Reset paused/failed/cancelled states before restarting
        if manifest.status in ("PAUSED", "FAILED", "CANCELLED"):
            if not manifest.completed_stages:
                manifest.status = PipelineState.SOURCE_READY.value
            else:
                manifest.status = manifest.completed_stages[-1]
            manifest.error = None
            manifest.failed_stage = None
            v2manifest.save_manifest(job_dir, manifest)

        req = self._request_from_manifest(
            manifest,
            job_id=job_id,
            job_dir=job_dir,
            overrides={},
            force_stage=force_stage,
        )
        return self.start_job(req)

    def _request_from_manifest(
        self,
        manifest: Any,
        *,
        job_id: str,
        job_dir: Path,
        overrides: Mapping[str, Any],
        force_stage: str | None,
    ) -> StudioJobRequest:
        """Rebuild a full run request from what the job recorded, plus overrides.

        `resume_job` used to rebuild the request from just the input path and
        the two languages, which silently reset the voice, gender, context and
        mixing knobs to their dataclass defaults — a resume of a `--voice puck`
        job came back as `fa-narrator-01` and re-synthesised everything in the
        wrong voice. Read the recorded parameter snapshot instead, so anything
        not explicitly overridden keeps the value the job already ran with.
        """
        recorded = manifest_params(manifest)
        params = {**recorded, **{k: v for k, v in overrides.items() if v is not None}}

        def _str(key: str, fallback: str) -> str:
            value = params.get(key)
            return str(value) if value not in (None, "") else fallback

        def _float(key: str, fallback: float) -> float:
            try:
                return float(params[key])  # type: ignore[arg-type]
            except (KeyError, TypeError, ValueError):
                return fallback

        source_lang = _str("source_language", manifest.source_language or "auto")
        target_lang = _str("target_language", manifest.target_language or "fa")
        # resolve_voice() rejects an empty name, so an unrecorded voice has to
        # fall back to the documented default rather than to nothing.
        voice = _str("voice", "fa-narrator-01")

        recorded_url = getattr(manifest, "source_url", None)
        input_exists = Path(manifest.input_path).exists() if manifest.input_path else False
        use_source_url = bool(recorded_url and not input_exists)

        return StudioJobRequest(
            input_path=None if use_source_url else manifest.input_path,
            source_url=recorded_url if use_source_url else None,
            output_path=_str("output_path", manifest.output_path) or None,
            job_id=job_id,
            job_dir=job_dir.parent.parent,
            source_language=source_lang,
            target_language=target_lang,
            pipeline_mode=_str("pipeline_mode", "regular"),
            voice=voice,
            gender=_str("gender", "auto"),
            context=_str("context", "auto"),
            vocal_removal=_str("vocal_removal", "auto"),
            mute_speech=bool(params.get("mute_speech", False)),
            tts_strategy=_str("tts_strategy", "balanced"),
            bed_db=_float("bed_db", -28.0),
            dialogue_db=_float("dialogue_db", 4.0),
            resume=True,
            force_stage=force_stage,
            gemini_model=params.get("gemini_model") or None,
            translation_model=params.get("translation_model") or None,
            transcribe_model=params.get("transcribe_model") or None,
            tts_model=params.get("tts_model") or None,
            repair_model=params.get("repair_model") or None,
            api_keys=self.config.google_api_keys,
        )

    def preview_rerun(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """What a re-run *would* do. Read-only — deletes nothing, starts nothing.

        The CLI prints this before committing, because a re-run spends API
        money and overwrites the rendered output; the user should see which
        stages survive and which are thrown away before that happens.
        """
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")
        manifest = v2manifest.load_manifest(job_dir)
        if not manifest.input_path:
            raise ConfigurationError(f"Job {job_id} has no recorded input path; re-run needs the original source video")
        plan = plan_rerun(manifest_params(manifest), dict(overrides), from_stage=from_stage)
        plan.invalidated_artifacts = [
            p.relative_to(job_dir).as_posix() for p in stage_artifact_paths(job_dir, plan.stage) if p.exists()
        ]
        self._log_rerun(job_id, plan, verb="Would re-run")
        return self._rerun_report(job_id, plan)

    def rerun_job(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Re-run an existing job with new parameters, reusing the earlier stages.

        Starts the run in the background and returns the resulting plan plus
        the job snapshot. See :meth:`rerun_job_sync` for the blocking form.
        """
        plan, req = self._prepare_rerun(job_id, overrides, from_stage=from_stage, base_dir=base_dir)
        status = self.start_job(req)
        self._log_rerun(job_id, plan, verb="Re-running")
        self._emit_rerun_event(job_id, plan)
        return {**self._rerun_report(job_id, plan), "job": status}

    def rerun_job_sync(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        base_dir: Path | None = None,
    ) -> Path:
        """Re-run a job synchronously to completion (for CLI use)."""
        plan, req = self._prepare_rerun(job_id, overrides, from_stage=from_stage, base_dir=base_dir)
        self._log_rerun(job_id, plan, verb="Re-running")
        self._emit_rerun_event(job_id, plan)
        base_dir_resolved, resolved_id, ctx = self._build_context(req)
        return asyncio.run(self._run_job_wrapper(base_dir_resolved, resolved_id, ctx, resume=True))

    def _prepare_rerun(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None,
        base_dir: Path | None,
    ) -> tuple[RerunPlan, StudioJobRequest]:
        """Plan a re-run, invalidate what it will recompute, and build its request.

        Order matters: drop the derived files and reset the project *before*
        pruning the manifest, so an interruption part-way through leaves the
        manifest describing exactly the stages that are still valid on disk.
        """
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")

        manifest = v2manifest.load_manifest(job_dir)
        if not manifest.input_path:
            raise ConfigurationError(f"Job {job_id} has no recorded input path; re-run needs the original source video")
        running = self._active_tasks.get(job_id)
        if running and not running.done():
            raise ConfigurationError(f"Job {job_id} is already currently running")

        recorded = manifest_params(manifest)
        plan = plan_rerun(recorded, dict(overrides), from_stage=from_stage)

        plan.invalidated_artifacts = invalidate_stage_artifacts(job_dir, plan.stage)

        project = load_project(job_dir)
        if project is not None:
            target_lang = plan.merged.get("target_language") or manifest.target_language
            reset_project_derived(project, plan.stage, target_language=target_lang)
            save_project(job_dir, project)

        manifest.params = plan.merged
        if plan.merged.get("source_language"):
            manifest.source_language = str(plan.merged["source_language"])
        if plan.merged.get("target_language"):
            manifest.target_language = str(plan.merged["target_language"])
        if plan.merged.get("output_path"):
            manifest.output_path = str(plan.merged["output_path"])
        prune_stages(manifest, plan.stage)
        v2manifest.save_manifest(job_dir, manifest)

        req = self._request_from_manifest(
            manifest,
            job_id=job_id,
            job_dir=job_dir,
            overrides=plan.merged,
            force_stage=plan.stage,
        )
        return plan, req

    @staticmethod
    def _rerun_report(job_id: str, plan: RerunPlan) -> dict[str, Any]:
        """Format a plan for the API response, the SSE event and the CLI.

        Deliberately side-effect free: `preview_rerun` and the real re-run both
        call it, and a preview re-runs nothing, so it must not log as if it did.
        """
        return {
            "status": "rerunning",
            "job_id": job_id,
            "from_stage": plan.stage,
            "changed": {k: {"from": b, "to": a} for k, (b, a) in plan.changed.items()},
            "reused_stages": list(plan.reused_stages),
            "invalidated_artifacts": list(plan.invalidated_artifacts),
            "ignored_from_stage": plan.ignored_from_stage,
            "params": plan.merged,
        }

    @staticmethod
    def _log_rerun(job_id: str, plan: RerunPlan, *, verb: str) -> None:
        logger.info(
            "%s job %s from %s (changed: %s; reused: %s)",
            verb,
            job_id,
            plan.stage,
            ", ".join(sorted(plan.changed)) or "-",
            ", ".join(plan.reused_stages) or "-",
        )

    def _emit_rerun_event(self, job_id: str, plan: RerunPlan) -> None:
        self.emit_event(
            job_id,
            {
                "type": "job_rerun",
                "job_id": job_id,
                "from_stage": plan.stage,
                "changed": {k: {"from": b, "to": a} for k, (b, a) in plan.changed.items()},
                "reused_stages": list(plan.reused_stages),
                "invalidated_artifacts": list(plan.invalidated_artifacts),
                "ignored_from_stage": plan.ignored_from_stage,
            },
        )

    # ------------------------------------------------------------------
    # Duplicate (fork into a new job, leaving the original untouched)
    # ------------------------------------------------------------------
    def preview_duplicate(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        new_job_id: str | None = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """What duplicating a job *would* do. Read-only, like `preview_rerun`."""
        job_dir, manifest, plan, copy_id = self._plan_duplicate(
            job_id, overrides, from_stage=from_stage, new_job_id=new_job_id, base_dir=base_dir
        )
        report = self._rerun_report(job_id, plan)
        report.update(
            {
                "status": "would_duplicate",
                "new_job_id": copy_id,
                "new_job_dir": str(v2manifest.job_dir_for(job_dir.parent.parent, copy_id)),
                "copied_artifacts": [
                    p.relative_to(job_dir).as_posix() for p in kept_artifact_paths(job_dir, plan.stage) if p.exists()
                ],
            }
        )
        self._log_rerun(job_id, plan, verb="Would duplicate")
        return report

    def duplicate_job(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        new_job_id: str | None = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Copy an existing job into a new one, then re-run the copy.

        The original is never read for anything but its recorded parameters and
        its reusable artifacts, and never written. Only the artifacts the
        re-run would have invalidated are left behind — `kept_artifact_paths`
        copies the upstream half and skips the rest, rather than copying
        everything and deleting half of it again.
        """
        plan, req, copy_id, copied = self._prepare_duplicate(
            job_id, overrides, from_stage=from_stage, new_job_id=new_job_id, base_dir=base_dir
        )
        status = self.start_job(req)
        self._log_rerun(copy_id, plan, verb="Re-running duplicate")
        self.emit_event(
            job_id,
            {
                "type": "job_duplicated",
                "job_id": job_id,
                "new_job_id": copy_id,
                "from_stage": plan.stage,
                "changed": {k: {"from": b, "to": a} for k, (b, a) in plan.changed.items()},
                "reused_stages": list(plan.reused_stages),
                "copied_artifacts": copied,
            },
        )
        report = self._rerun_report(copy_id, plan)
        report.update(
            {
                "status": "duplicating",
                "source_job_id": job_id,
                "new_job_id": copy_id,
                "copied_artifacts": copied,
                "job": status,
            }
        )
        return report

    def duplicate_job_sync(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        new_job_id: str | None = None,
        base_dir: Path | None = None,
    ) -> Path:
        """Duplicate a job and run the copy synchronously to completion (CLI)."""
        plan, req, copy_id, copied = self._prepare_duplicate(
            job_id, overrides, from_stage=from_stage, new_job_id=new_job_id, base_dir=base_dir
        )
        self._log_rerun(copy_id, plan, verb="Re-running duplicate")
        self.emit_event(
            job_id,
            {
                "type": "job_duplicated",
                "job_id": job_id,
                "new_job_id": copy_id,
                "from_stage": plan.stage,
                "reused_stages": list(plan.reused_stages),
                "copied_artifacts": copied,
            },
        )
        base_dir_resolved, resolved_id, ctx = self._build_context(req)
        return asyncio.run(self._run_job_wrapper(base_dir_resolved, resolved_id, ctx, resume=True))

    def _plan_duplicate(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        new_job_id: str | None = None,
        base_dir: Path | None = None,
    ) -> tuple[Path, Any, RerunPlan, str]:
        """Resolve the original, the plan and the new job's id. Touches nothing."""
        job_dir = self.get_job_dir(job_id, base_dir)
        if not (job_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Job {job_id} manifest not found")
        manifest = v2manifest.load_manifest(job_dir)
        if not manifest.input_path:
            raise ConfigurationError(
                f"Job {job_id} has no recorded input path; duplicating needs the original source video"
            )
        running = self._active_tasks.get(job_id)
        if running and not running.done():
            raise ConfigurationError(f"Job {job_id} is already currently running")

        plan = plan_rerun(manifest_params(manifest), dict(overrides), from_stage=from_stage)
        copy_id = self._unique_job_id(job_dir.parent.parent, new_job_id or f"{job_id}-copy", source_id=job_id)
        return job_dir, manifest, plan, copy_id

    def _prepare_duplicate(
        self,
        job_id: str,
        overrides: Mapping[str, Any],
        *,
        from_stage: str | None = None,
        new_job_id: str | None = None,
        base_dir: Path | None = None,
    ) -> tuple[RerunPlan, StudioJobRequest, str, list[str]]:
        job_dir, manifest, plan, copy_id = self._plan_duplicate(
            job_id, overrides, from_stage=from_stage, new_job_id=new_job_id, base_dir=base_dir
        )
        base = job_dir.parent.parent
        copy_dir = v2manifest.job_dir_for(base, copy_id)
        if copy_dir.exists():
            raise ConfigurationError(f"Duplicate target already exists: {copy_dir}")
        # Same layout a normal job gets from create_job(), so every downstream
        # consumer (is_stage_complete, the media routes, the timeline) sees the
        # directory shape it expects.
        for sub in v2manifest.JOB_SUBDIRS:
            (copy_dir / sub).mkdir(parents=True, exist_ok=True)

        # 1. The copy gets its own source video, output path and job directory.
        #    Sharing the original's would mean deleting the copy deletes the
        #    original: `delete_job()` unlinks manifest.input_path, any upload
        #    with a matching name, and <input_stem>_dubbed.* next to the source.
        copy_input, copy_output = self._fork_media_paths(manifest, copy_id)
        # The merged params still carry the *original's* recorded output path,
        # and they are what the copy's request is built from. It has to be
        # replaced, or run_studio_job copies the copy's render over the
        # original's finished video.
        plan.merged["output_path"] = str(copy_output)

        # 2. Copy only what survives the re-run, then prune the copy's manifest.
        copied: list[str] = []
        for src in kept_artifact_paths(job_dir, plan.stage):
            if not src.exists():
                logger.info("Duplicate %s: %s is absent, the copy will rebuild it", copy_id, src.name)
                continue
            dst = copy_dir / src.relative_to(job_dir)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                # tts/, alignment/ and mix/ are recorded as whole directories,
                # so a copy that keeps them has to copy the tree, not the entry.
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            copied.append(src.relative_to(job_dir).as_posix())

        kept = set(STAGE_ORDER[: [s.value for s in STAGE_ORDER].index(plan.stage)])
        copy_manifest = v2manifest.JobManifest(
            job_id=copy_id,
            input_path=str(copy_input),
            # Same bytes as the original's input, so the runner's hash check
            # recognises the copy as belonging to the same source video.
            input_sha256=manifest.input_sha256 or v2manifest.sha256_file(copy_input),
            output_path=str(copy_output),
            source_url=getattr(manifest, "source_url", None),
            source_language=str(plan.merged.get("source_language") or manifest.source_language),
            target_language=str(plan.merged.get("target_language") or manifest.target_language),
            source_duration_ms=manifest.source_duration_ms,
            models=dict(manifest.models),
            completed_stages=[s for s in manifest.completed_stages if s in kept],
            skipped_stages=(
                list(getattr(manifest, "skipped_stages", []) or [])
                if str(plan.merged.get("pipeline_mode") or "regular").strip().lower() == "live_translate"
                else []
            ),
            mode_meta={"pipeline_mode": str(plan.merged.get("pipeline_mode") or "regular").strip().lower()},
            artifacts={k: v for k, v in manifest.artifacts.items()},
            stage_artifacts={k: v for k, v in manifest.stage_artifacts.items() if k in kept},
            params=dict(plan.merged),
            # QA decisions are the point of a fork; carry them over.
            manual_overrides=list(manifest.manual_overrides),
        )
        prune_stages(copy_manifest, plan.stage)
        copy_manifest.status = (
            copy_manifest.completed_stages[-1] if copy_manifest.completed_stages else PipelineState.SOURCE_READY.value
        )
        v2manifest.save_manifest(copy_dir, copy_manifest)

        # 3. The copied project.json still carries the original's translation,
        #    audio paths and language. Only the copy may be rewritten.
        project = load_project(copy_dir)
        if project is not None:
            project.project_id = copy_id
            project.source_media = str(copy_input)
            reset_project_derived(
                project,
                plan.stage,
                target_language=copy_manifest.target_language,
            )
            save_project(copy_dir, project)

        logger.info(
            "Duplicated job %s -> %s (copied %d artifact(s) from %s)",
            job_id,
            copy_id,
            len(copied),
            plan.stage,
        )
        req = self._request_from_manifest(
            copy_manifest,
            job_id=copy_id,
            job_dir=copy_dir,
            overrides=plan.merged,
            force_stage=plan.stage,
        )
        return plan, req, copy_id, copied

    def _fork_media_paths(self, manifest: Any, copy_id: str) -> tuple[Path, Path]:
        """Give the copy its own source video and its own output file.

        The source is hard-linked rather than copied where the filesystem allows
        it: a link is free, and unlinking one name leaves the other's bytes
        intact, which is exactly the property `delete_job` needs. The output
        path is always distinct, because `run_studio_job` copies the rendered
        result to it and would otherwise overwrite the original's video.
        """
        base = Path(self.base_dir).resolve()
        original_input = Path(manifest.input_path).expanduser()
        if not original_input.is_absolute():
            original_input = (Path.cwd() / original_input).resolve()

        copy_input = base / "uploads" / f"{copy_id}{original_input.suffix or '.mp4'}"
        copy_input.parent.mkdir(parents=True, exist_ok=True)
        if not copy_input.exists():
            try:
                os.link(original_input, copy_input)
            except OSError:
                # Different volume, or a filesystem without hard links. A real
                # copy is the safe fallback; the cost is disk, not correctness.
                shutil.copy2(original_input, copy_input)

        original_output = str(manifest.output_path or "").strip()
        if original_output:
            out = Path(original_output).expanduser()
            if not out.is_absolute():
                out = (Path.cwd() / out).resolve()
        else:
            out = original_input.parent / f"{original_input.stem}_dubbed.mp4"
        copy_output = self._unique_sibling(out, copy_id)
        return copy_input, copy_output

    @staticmethod
    def _unique_sibling(path: Path, copy_id: str) -> Path:
        """A path next to `path` that does not exist yet, keyed on `copy_id`."""
        candidate = path.with_name(f"{path.stem}_{copy_id}{path.suffix}")
        if not candidate.exists():
            return candidate
        n = 2
        while (sibling := path.with_name(f"{path.stem}_{copy_id}-{n}{path.suffix}")).exists():
            n += 1
        return sibling

    @staticmethod
    def _unique_job_id(base_dir: Path, desired: str, *, source_id: str | None = None) -> str:
        """A free job directory name for a copy of `source_id`.

        Sanitised like a Studio job title, because `--as`/the UI's name field is
        user input that becomes a directory. `job_dir_for` still rejects path
        separators as a backstop.
        """
        try:
            stem = sanitize_job_id(desired)
        except ConfigurationError as exc:
            raise ConfigurationError(f"Invalid name for the duplicate: {exc}") from exc
        if stem == source_id:
            # A copy that reuses the original's directory name would overwrite it.
            stem = f"{stem}-copy"
        if not v2manifest.job_dir_for(base_dir, stem).exists():
            return stem
        n = 2
        while v2manifest.job_dir_for(base_dir, f"{stem}-{n}").exists():
            n += 1
        return f"{stem}-{n}"

    def pause_job(self, job_id: str) -> bool:
        """Pause a running job cooperatively, terminating active child processes and preserving state."""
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
            token.pause()

        killed_procs = SubprocessManager.terminate_job(job_id)

        if task and hasattr(task, "cancel"):
            task.cancel()

        try:
            job_dir = self.get_job_dir(job_id)
            if (job_dir / "manifest.json").exists():
                manifest = v2manifest.load_manifest(job_dir)
                if manifest.status != "COMPLETED":
                    manifest.status = "PAUSED"
                    manifest.error = None
                    manifest.failed_stage = None
                    v2manifest.save_manifest(job_dir, manifest)
                    v2manifest._notify_stage_listeners(job_dir, "PAUSED", manifest)
        except Exception as exc:
            logger.warning("Error marking manifest paused for %s: %s", job_id, exc)

        self.emit_event(
            job_id,
            {
                "event": "stage_paused",
                "type": "job_paused",
                "job_id": job_id,
                "status": "PAUSED",
                "terminated_processes": killed_procs,
            },
        )
        logger.info("Job %s paused (terminated %d subprocesses)", job_id, killed_procs)
        return True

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

    def delete_job(self, job_id: str, base_dir: Path | None = None) -> dict[str, Any]:
        """Permanently delete a job and all associated data on disk.

        This removes:
        - Running background processes and cancellation tokens
        - Source video file (manifest.input_path and any matching upload)
        - Target dubbed video file(s) (output_path, final.mp4, and <input>_dubbed.*)
        - Entire job directory and all intermediate stage artifacts
        - Empty parent .job container directories if applicable
        """
        if not job_id or not isinstance(job_id, str):
            raise ValueError("Invalid job_id: must be a non-empty string")
        if ".." in job_id or "/" in job_id or "\\" in job_id:
            raise ValueError(f"Invalid job_id (path traversal prohibited): {job_id!r}")

        # 1. If job is currently running or paused, cancel and terminate it
        self.cancel_job(job_id)
        task = self._active_tasks.pop(job_id, None)
        if task and hasattr(task, "cancel"):
            task.cancel()
        self._cancel_tokens.pop(job_id, None)
        SubprocessManager.terminate_job(job_id)

        # 2. Locate the job directory
        job_dir = self.get_job_dir(job_id, base_dir)
        has_dir = job_dir.exists()
        has_manifest = (job_dir / "manifest.json").exists()

        if not has_dir and not has_manifest:
            raise FileNotFoundError(f"Job {job_id} not found in {job_dir.parent}")

        # 3. Read manifest to identify all associated files
        manifest: v2manifest.JobManifest | None = None
        if has_manifest:
            try:
                manifest = v2manifest.load_manifest(job_dir)
            except Exception as exc:
                logger.warning("Could not read manifest for job %s prior to deletion: %s", job_id, exc)

        deleted_files: list[str] = []
        deleted_dirs: list[str] = []

        def _safe_unlink(p: Path) -> bool:
            try:
                if p.exists() and p.is_file():
                    try:
                        p.unlink(missing_ok=True)
                        return True
                    except PermissionError:
                        os.chmod(p, stat.S_IWRITE)
                        p.unlink(missing_ok=True)
                        return True
            except Exception as exc:
                logger.warning("Could not delete file %s: %s", p, exc)
            return False

        # 4. Delete source video
        input_path_str = getattr(manifest, "input_path", None) if manifest else None
        if input_path_str:
            src_p = Path(input_path_str)
            if not src_p.is_absolute():
                src_p = (Path.cwd() / src_p).resolve()
            else:
                src_p = src_p.resolve()
            if _safe_unlink(src_p):
                deleted_files.append(str(src_p))

        # Check for uploads in base_dir / "uploads"
        uploads_dir = Path(self.base_dir) / "uploads"
        if uploads_dir.exists():
            try:
                for up_file in uploads_dir.iterdir():
                    if up_file.is_file():
                        matches_id = up_file.stem == job_id or up_file.stem.startswith(f"{job_id}_")
                        matches_name = bool(input_path_str and up_file.name == Path(input_path_str).name)
                        if matches_id or matches_name:
                            if _safe_unlink(up_file):
                                deleted_files.append(str(up_file))
            except Exception as exc:
                logger.warning("Error scanning uploads dir during job deletion: %s", exc)

        # 5. Delete target dubbed video(s)
        # Check explicit output_path in manifest if present
        output_path_str = getattr(manifest, "output_path", None) if manifest else None
        if output_path_str:
            out_p = Path(output_path_str)
            if not out_p.is_absolute():
                out_p = (Path.cwd() / out_p).resolve()
            else:
                out_p = out_p.resolve()
            if _safe_unlink(out_p):
                deleted_files.append(str(out_p))

        # Check default dubbed target file next to source video
        if input_path_str:
            src_p = Path(input_path_str)
            if not src_p.is_absolute():
                src_p = (Path.cwd() / src_p).resolve()
            else:
                src_p = src_p.resolve()
            for ext in [".mp4", ".mkv", ".webm", ".mov", ".avi"]:
                cand = src_p.parent / f"{src_p.stem}_dubbed{ext}"
                if _safe_unlink(cand):
                    deleted_files.append(str(cand))

        # Check any other artifacts outside job_dir
        if manifest and manifest.artifacts:
            for art_key, art_val in manifest.artifacts.items():
                if not art_val:
                    continue
                art_p = Path(art_val)
                if not art_p.is_absolute():
                    art_p = (job_dir / art_p).resolve()
                else:
                    art_p = art_p.resolve()
                try:
                    if not art_p.is_relative_to(job_dir.resolve()):
                        if _safe_unlink(art_p):
                            deleted_files.append(str(art_p))
                except (ValueError, OSError):
                    pass

        # 6. Delete the entire job directory
        def _remove_readonly(func: Any, path: str, exc_info: Any) -> None:
            try:
                os.chmod(path, stat.S_IWRITE)
                func(path)
            except Exception:
                pass

        if job_dir.exists():
            try:
                shutil.rmtree(job_dir, onerror=_remove_readonly)
                deleted_dirs.append(str(job_dir))
            except Exception as exc:
                logger.warning("Error removing job_dir %s: %s", job_dir, exc)

        # 7. Clean up empty parent .job containers if applicable
        parent_jobs = job_dir.parent
        if parent_jobs.name == "jobs" and parent_jobs.exists():
            try:
                if not any(parent_jobs.iterdir()):
                    parent_container = parent_jobs.parent
                    shutil.rmtree(parent_jobs, ignore_errors=True)
                    if parent_container.name.endswith(".job") and parent_container.exists():
                        if not any(parent_container.iterdir()):
                            shutil.rmtree(parent_container, ignore_errors=True)
            except Exception:
                pass

        # 8. Notify subscribers and log
        self.emit_event(
            job_id,
            {
                "event": "job_deleted",
                "type": "job_deleted",
                "job_id": job_id,
            },
        )

        logger.info(
            "Job %s deleted successfully (removed %d files, %d dirs)",
            job_id,
            len(deleted_files),
            len(deleted_dirs),
        )

        return {
            "job_id": job_id,
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
        }

    async def run_job_async(self, req: StudioJobRequest) -> Path:
        """Run job as an awaitable coroutine to completion (returns final video path)."""
        base_dir, job_id, ctx = self._build_context(req)
        return await self._run_job_wrapper(base_dir, job_id, ctx, resume=req.resume, source_url=req.source_url)

    def run_job_sync(self, req: StudioJobRequest) -> Path:
        """Run job synchronously to completion (for CLI use)."""
        return asyncio.run(self.run_job_async(req))

    async def _run_job_wrapper(
        self,
        base_dir: Path,
        job_id: str,
        ctx: StudioContext,
        resume: bool,
        source_url: str | None = None,
    ) -> Path:
        from app.util.process_manager import JobCancelledError, JobPausedError

        self.emit_event(job_id, {"type": "job_started", "job_id": job_id})
        try:
            if source_url:
                job_dir = v2manifest.job_dir_for(base_dir, job_id)
                need_download = True
                if ctx.input_path.exists():
                    try:
                        probe_media(ctx.input_path)
                        need_download = False
                    except Exception:
                        need_download = True

                if need_download:
                    from app.studio.ingest import execute_source_download
                    from app.util.async_subprocess import run_blocking

                    cookies_path = getattr(ctx, "cookies_path", None) or getattr(self.config, "cookies_path", None)
                    cookies_from_browser = getattr(ctx, "cookies_from_browser", None) or getattr(
                        self.config, "cookies_from_browser", None
                    )

                    await run_blocking(
                        execute_source_download,
                        normalized_url=source_url,
                        target_input_path=ctx.input_path,
                        job_dir=job_dir,
                        job_id=job_id,
                        cancel_token=ctx.cancel_token,
                        runner=self.downloader_runner,
                        emit_event_fn=self.emit_event,
                        cookies_path=cookies_path,
                        cookies_from_browser=cookies_from_browser,
                    )

            final = await run_studio_job(base_dir, job_id, ctx, resume=resume)
            self.emit_event(job_id, {"type": "job_completed", "job_id": job_id, "final": str(final)})
            return final
        except JobCancelledError:
            self.emit_event(job_id, {"type": "job_cancelled", "job_id": job_id})
            logger.info("Job %s cancelled", job_id)
            raise
        except JobPausedError:
            self.emit_event(
                job_id,
                {"type": "job_paused", "event": "stage_paused", "job_id": job_id, "status": "PAUSED"},
            )
            logger.info("Job %s paused", job_id)
            raise
        except asyncio.CancelledError:
            token = self._cancel_tokens.get(job_id)
            if token and token.is_paused():
                self.emit_event(
                    job_id,
                    {"type": "job_paused", "event": "stage_paused", "job_id": job_id, "status": "PAUSED"},
                )
                logger.info("Job %s paused", job_id)
            else:
                self.emit_event(job_id, {"type": "job_cancelled", "job_id": job_id})
                logger.info("Job %s cancelled", job_id)
            raise
        except Exception as exc:
            try:
                job_dir = v2manifest.job_dir_for(base_dir, job_id)
                manifest = v2manifest.load_manifest(job_dir)
                manifest.failure = to_failure_dict(exc)
                v2manifest.save_manifest(job_dir, manifest)
            except Exception as manifest_exc:
                logger.warning("Failed to persist failure metadata for job %s: %s", job_id, manifest_exc)
            self.emit_event(job_id, {"type": "job_failed", "job_id": job_id, "error": str(exc)})
            logger.exception("Job %s failed: %s", job_id, exc)
            raise
        finally:
            self._active_tasks.pop(job_id, None)
            self._cancel_tokens.pop(job_id, None)
            SubprocessManager.terminate_job(job_id)
