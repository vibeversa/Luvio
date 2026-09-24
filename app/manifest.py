"""Durable job manifest + content-addressed artifact cache (JSON first).

Rule enforced here: a stage is complete only when its artifact exists on
disk and validates — never on provider success alone. SQLite/queue comes
later, only if multi-job concurrency demands it.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


MANIFEST_VERSION = "manifest-v1"


@dataclass
class JobManifest:
    job_id: str
    input_path: str
    input_sha256: str
    pipeline_version: str
    source_language: str
    target_language: str
    created_at: float
    completed_stages: list[str] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    failed_stage: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "JobManifest":
        return JobManifest(
            job_id=str(data["job_id"]),
            input_path=str(data.get("input_path", "")),
            input_sha256=str(data.get("input_sha256", "")),
            pipeline_version=str(data.get("pipeline_version", MANIFEST_VERSION)),
            source_language=str(data.get("source_language", "en")),
            target_language=str(data.get("target_language", "fa")),
            created_at=float(data.get("created_at", 0.0)),
            completed_stages=list(data.get("completed_stages", [])),
            artifacts=dict(data.get("artifacts", {})),
            failed_stage=data.get("failed_stage"),
            error=data.get("error"),
        )


def sha256_file(path: Path, *, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def cache_key(*parts: str) -> str:
    """Stage cache key: hash of exactly the inputs affecting that stage."""
    h = hashlib.sha256()
    for p in parts:
        h.update(b"\x00")
        h.update(p.encode("utf-8"))
    return h.hexdigest()[:32]


def job_dir_for(base: Path, job_id: str) -> Path:
    if not job_id or not isinstance(job_id, str):
        raise ValueError("Invalid job_id: must be a non-empty string")
    if ".." in job_id or "/" in job_id or "\\" in job_id:
        raise ValueError(f"Invalid job_id (path traversal prohibited): {job_id!r}")
    return Path(base) / "jobs" / job_id


def create_manifest(
    job_dir: Path,
    *,
    input_path: Path,
    source_language: str = "en",
    target_language: str = "fa",
    pipeline_version: str = MANIFEST_VERSION,
) -> JobManifest:
    job_dir.mkdir(parents=True, exist_ok=True)
    manifest = JobManifest(
        job_id=job_dir.name or uuid.uuid4().hex[:12],
        input_path=str(input_path),
        input_sha256=sha256_file(input_path) if input_path.exists() else "",
        pipeline_version=pipeline_version,
        source_language=source_language,
        target_language=target_language,
        created_at=time.time(),
    )
    save_manifest(job_dir, manifest)
    return manifest


def manifest_path(job_dir: Path) -> Path:
    return Path(job_dir) / "manifest.json"


def save_manifest(job_dir: Path, manifest: JobManifest) -> None:
    manifest_path(job_dir).write_text(
        json.dumps(manifest.to_dict(), indent=2), encoding="utf-8"
    )


def load_manifest(job_dir: Path) -> JobManifest:
    return JobManifest.from_dict(
        json.loads(manifest_path(job_dir).read_text(encoding="utf-8"))
    )


def mark_stage_complete(
    job_dir: Path,
    stage: str,
    artifacts: dict[str, str] | None = None,
) -> JobManifest:
    """Mark complete only if every listed artifact exists and is non-empty."""
    manifest = load_manifest(job_dir)
    for _name, rel in (artifacts or {}).items():
        p = Path(job_dir) / rel
        if not p.exists() or p.stat().st_size == 0:
            raise ValueError(f"refusing to mark {stage}: missing artifact {rel}")
        manifest.artifacts[_name] = rel
    if stage not in manifest.completed_stages:
        manifest.completed_stages.append(stage)
    manifest.failed_stage = None
    manifest.error = None
    save_manifest(job_dir, manifest)
    return manifest


def mark_failed(job_dir: Path, stage: str, error: str) -> JobManifest:
    manifest = load_manifest(job_dir)
    manifest.failed_stage = stage
    manifest.error = error
    save_manifest(job_dir, manifest)
    return manifest


def is_stage_complete(job_dir: Path, stage: str) -> bool:
    try:
        return stage in load_manifest(job_dir).completed_stages
    except FileNotFoundError:
        return False
