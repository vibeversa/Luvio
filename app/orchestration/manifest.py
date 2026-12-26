"""V2 job manifest with resume support (PLAN sections 32, 33, 46).

Layout:
    .dub/jobs/<job-id>/
        manifest.json
        source/ transcript/ translation/ tts/ alignment/ mix/ output/

A stage is complete only when its artifact exists on disk and validates,
never on provider success alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
import wave
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.domain.enums import PipelineState
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_STT_MODEL,
    DEFAULT_BATCH_TTS_MODEL,
    DEFAULT_TRANSLATION_MODEL,
)

MANIFEST_VERSION = "dub-v2"
JOB_SUBDIRS = ("source", "transcript", "translation", "tts", "alignment", "mix", "output")


@dataclass
class JobManifest:
    job_id: str
    input_path: str = ""
    input_sha256: str = ""
    output_path: str = ""
    source_url: str | None = None
    pipeline_version: str = MANIFEST_VERSION
    source_language: str = "en"
    target_language: str = "fa"
    source_duration_ms: int = 0
    status: str = PipelineState.SOURCE_READY.value
    models: dict[str, str] = field(
        default_factory=lambda: {
            "transcribe": DEFAULT_BATCH_STT_MODEL,
            "translation": DEFAULT_TRANSLATION_MODEL,
            "tts": DEFAULT_BATCH_TTS_MODEL,
        }
    )
    completed_stages: list[str] = field(default_factory=list)
    skipped_stages: list[str] = field(default_factory=list)
    mode_meta: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, str] = field(default_factory=dict)
    stage_artifacts: dict[str, dict[str, str]] = field(default_factory=dict)
    # Snapshot of the parameters a run was *requested* with (not the models it
    # happened to use). Without it there is no way to tell a re-run with new
    # params from a plain resume — see app/orchestration/rerun.py.
    params: dict[str, Any] = field(default_factory=dict)
    manual_overrides: list[dict[str, Any]] = field(default_factory=list)
    failed_stage: str | None = None
    error: str | None = None
    # Populated when the job fails; shape is {"code", "retryable", "suggested_actions", "message"} from app.errors.to_failure_dict. Older manifests have failure=None.
    failure: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> JobManifest:
        failure_val = data.get("failure")
        return JobManifest(
            job_id=str(data["job_id"]),
            input_path=str(data.get("input_path", "")),
            input_sha256=str(data.get("input_sha256", "")),
            output_path=str(data.get("output_path", "")),
            source_url=data.get("source_url"),
            pipeline_version=str(data.get("pipeline_version", MANIFEST_VERSION)),
            source_language=str(data.get("source_language", "en")),
            target_language=str(data.get("target_language", "fa")),
            source_duration_ms=int(data.get("source_duration_ms", 0)),
            status=str(data.get("status", PipelineState.SOURCE_READY.value)),
            models=dict(data.get("models", {})),
            completed_stages=list(data.get("completed_stages", [])),
            skipped_stages=list(data.get("skipped_stages", [])),
            mode_meta=dict(data.get("mode_meta", {})),
            artifacts=dict(data.get("artifacts", {})),
            stage_artifacts=dict(data.get("stage_artifacts", {})),
            params=dict(data.get("params", {})),
            manual_overrides=list(data.get("manual_overrides", [])),
            failed_stage=data.get("failed_stage"),
            error=data.get("error"),
            failure=dict(failure_val) if isinstance(failure_val, dict) else None,
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
        )


def job_dir_for(base: Path, job_id: str) -> Path:
    if not job_id or not isinstance(job_id, str):
        raise ValueError("Invalid job_id: must be a non-empty string")
    if ".." in job_id or "/" in job_id or "\\" in job_id:
        raise ValueError(f"Invalid job_id (path traversal prohibited): {job_id!r}")
    return Path(base) / "jobs" / job_id


def manifest_path(job_dir: Path) -> Path:
    return Path(job_dir) / "manifest.json"


def sha256_file(path: Path, *, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def create_job(
    base: Path,
    *,
    job_id: str | None = None,
    input_path: Path | None = None,
    output_path: Path | None = None,
    source_url: str | None = None,
    source_language: str = "en",
    target_language: str = "fa",
    models: dict[str, str] | None = None,
) -> tuple[Path, JobManifest]:
    jid = job_id or uuid.uuid4().hex[:12]
    job_dir = job_dir_for(Path(base), jid)
    for sub in JOB_SUBDIRS:
        (job_dir / sub).mkdir(parents=True, exist_ok=True)
    p_in = Path(input_path) if input_path else None
    p_out = Path(output_path) if output_path else None
    manifest = JobManifest(
        job_id=jid,
        input_path=str(p_in) if p_in else "",
        input_sha256=sha256_file(p_in) if p_in and p_in.exists() else "",
        output_path=str(p_out) if p_out else "",
        source_url=source_url,
        source_language=source_language,
        target_language=target_language,
        models=models or JobManifest(job_id=jid).models,
    )
    save_manifest(job_dir, manifest)
    return job_dir, manifest


def atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _validate_artifact(path: Path) -> bool:
    """Validate that artifact exists, is non-empty, and structurally valid."""
    if not path.exists():
        return False
    if path.is_file() and path.stat().st_size == 0:
        return False
    if path.suffix == ".json":
        try:
            json.loads(path.read_text(encoding="utf-8"))
            return True
        except (OSError, json.JSONDecodeError):
            return False
    if path.suffix == ".wav":
        try:
            with wave.open(str(path), "rb") as w:
                return w.getnframes() > 0 and w.getframerate() > 0
        except (OSError, wave.Error):
            return False
    return True


def save_manifest(job_dir: Path, manifest: JobManifest) -> None:
    manifest.updated_at = time.time()
    atomic_write_json(manifest_path(job_dir), manifest.to_dict())


def load_manifest(job_dir: Path) -> JobManifest:
    return JobManifest.from_dict(json.loads(manifest_path(job_dir).read_text(encoding="utf-8")))


def add_manual_override(
    job_dir: Path,
    stage: str,
    segment_id: str,
    original_confidence: float | None = None,
    approved_by: str = "user",
    reason: str = "",
) -> dict[str, Any]:
    """Persist a durable manual override to the manifest when a user approves a segment."""
    manifest = load_manifest(job_dir)
    override_record = {
        "stage": stage,
        "segment_id": segment_id,
        "original_confidence": original_confidence,
        "approved_at": time.time(),
        "approved_by": approved_by,
        "reason": reason,
    }
    manifest.manual_overrides = [
        o for o in manifest.manual_overrides if not (o.get("stage") == stage and o.get("segment_id") == segment_id)
    ]
    manifest.manual_overrides.append(override_record)
    save_manifest(job_dir, manifest)
    return override_record


_stage_listeners: list[Callable[[Path, str, JobManifest], None]] = []


def add_stage_listener(callback: Callable[[Path, str, JobManifest], None]) -> None:
    if callback not in _stage_listeners:
        _stage_listeners.append(callback)


def remove_stage_listener(callback: Callable[[Path, str, JobManifest], None]) -> None:
    if callback in _stage_listeners:
        _stage_listeners.remove(callback)


def _notify_stage_listeners(job_dir: Path, stage: str, manifest: JobManifest) -> None:
    for cb in list(_stage_listeners):
        try:
            cb(job_dir, stage, manifest)
        except Exception:
            pass


def mark_stage_complete(
    job_dir: Path,
    stage: str | PipelineState,
    artifacts: dict[str, str] | None = None,
) -> JobManifest:
    """Mark complete only if every listed artifact exists and validates."""
    name = stage.value if isinstance(stage, PipelineState) else str(stage)
    manifest = load_manifest(job_dir)
    stage_refs: dict[str, str] = {}
    for key, rel in (artifacts or {}).items():
        p = Path(job_dir) / rel
        if not _validate_artifact(p):
            raise ValueError(f"refusing to mark {name}: missing artifact {rel}")
        manifest.artifacts[key] = rel
        stage_refs[key] = rel
    manifest.stage_artifacts[name] = stage_refs
    if name not in manifest.completed_stages:
        manifest.completed_stages.append(name)
    manifest.status = name
    manifest.failed_stage = None
    manifest.error = None
    save_manifest(job_dir, manifest)
    _notify_stage_listeners(job_dir, name, manifest)
    return manifest


def mark_failed(job_dir: Path, stage: str | PipelineState, error: str) -> JobManifest:
    name = stage.value if isinstance(stage, PipelineState) else str(stage)
    manifest = load_manifest(job_dir)
    manifest.failed_stage = name
    manifest.status = PipelineState.FAILED.value
    manifest.error = error
    save_manifest(job_dir, manifest)
    _notify_stage_listeners(job_dir, "FAILED", manifest)
    return manifest


def is_stage_complete(job_dir: Path, stage: str | PipelineState) -> bool:
    name = stage.value if isinstance(stage, PipelineState) else str(stage)
    try:
        manifest = load_manifest(job_dir)
        if name not in manifest.completed_stages:
            return False

        # 1. Strict validation for TTS_PARTIAL: all planned chunk WAVs must exist and validate
        if name == "TTS_PARTIAL":
            tts_dir = Path(job_dir) / "tts"
            if not tts_dir.is_dir():
                return False
            proj_file = Path(job_dir) / "project.json"
            if proj_file.exists():
                try:
                    from app.domain.models import DubbingProject
                    from app.tts.chunking import plan_chunks, speaker_voice_map_for_project
                    from app.tts.service import chunk_filename

                    project = DubbingProject.from_dict(json.loads(proj_file.read_text(encoding="utf-8")))
                    chunks = plan_chunks(project.segments, speaker_voice_map=speaker_voice_map_for_project(project))
                    expected = [tts_dir / chunk_filename(c.chunk_id) for c in chunks]
                    if not expected or not all(_validate_artifact(p) for p in expected):
                        return False
                except Exception:
                    return False
            refs = manifest.stage_artifacts.get(name)
            if refs:
                if not all(_validate_artifact(Path(job_dir) / rel) for rel in refs.values()):
                    return False
            else:
                wavs = list(tts_dir.glob("*.wav"))
                if not wavs or not all(_validate_artifact(p) for p in wavs):
                    return False
            return True

        # 2. Check stage_artifacts registry if present
        refs = manifest.stage_artifacts.get(name)
        if refs is not None and len(refs) > 0:
            return all(_validate_artifact(Path(job_dir) / rel) for rel in refs.values())

        # 3. Fallback when refs is missing or empty: validate canonical artifacts
        fallback_map: dict[str, tuple[str, ...]] = {
            "SOURCE_READY": ("source/audio.wav",),
            "TRANSCRIBED": ("transcript/words.json",),
            "SEGMENTED": ("project.json",),
            "TRANSLATED": ("project.json",),
            "ALIGNED": ("project.json",),
            "TIMED": ("project.json",),
            "MIXED": ("mix/mixed.wav",),
            "RENDERED": ("output/final.mp4",),
            "COMPLETED": ("output/final.mp4",),
        }
        fallback_files = fallback_map.get(name)
        if not fallback_files or not all(_validate_artifact(Path(job_dir) / rel) for rel in fallback_files):
            return False

        # Deep semantic verification for stages sharing project.json when stage_artifacts is absent
        if name in ("TRANSLATED", "ALIGNED", "TIMED"):
            try:
                proj_data = json.loads((Path(job_dir) / "project.json").read_text(encoding="utf-8"))
                segs = proj_data.get("segments", [])
                if not segs:
                    return False
                if name == "TRANSLATED":
                    # Target text must be populated
                    if not any((s.get("target_text") or "").strip() for s in segs):
                        return False
                elif name == "ALIGNED":
                    # Must have target transcript sidecar or segments with audio path/durations
                    has_sidecar = (Path(job_dir) / "alignment" / "target-transcript.json").is_file()
                    has_aligned = any(
                        bool(s.get("generated_audio_path")) or bool(s.get("target_audio_duration_ms")) for s in segs
                    )
                    if not (has_sidecar or has_aligned):
                        return False
                elif name == "TIMED":
                    # Must have mix/segment-timing.json or mix/fitted
                    has_timing = (Path(job_dir) / "mix" / "segment-timing.json").is_file()
                    has_fitted = (Path(job_dir) / "mix" / "fitted").is_dir()
                    if not (has_timing or has_fitted):
                        return False
            except Exception:
                return False

        return True
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False


def artifact_path(job_dir: Path, *parts: str) -> Path:
    return Path(job_dir, *parts)
