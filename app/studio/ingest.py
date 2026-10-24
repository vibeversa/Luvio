"""Source media URL ingestion helper module for StudioApplication.

Handles URL validation, path derivation, manifest preparation, resume checking,
and download execution with status emission and error scrubbing.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.domain.enums import PipelineState
from app.errors import ConfigurationError, InputMediaError, MediaDownloadError, to_failure_dict
from app.media.download import (
    DEFAULT_DOWNLOAD_TIMEOUT,
    download_media_url,
    redact_url,
    scrub_text,
    validate_source_url,
)
from app.media.probe import probe_media
from app.orchestration import manifest as v2manifest
from app.util.process_manager import CancellationToken, JobCancelledError

logger = logging.getLogger("app.studio.ingest")


def derive_candidate_job_id(url: str) -> str:
    """Derive a safe, human-friendly job id candidate from a source URL."""
    try:
        parsed = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        v_id = q.get("v")
        if v_id and re.match(r"^[A-Za-z0-9_-]{6,16}$", v_id):
            return f"youtube_{v_id}"
        stem = Path(parsed.path).stem.strip()
        if stem and stem not in (".", "..", "watch", "video", "view"):
            clean = re.sub(r"[^A-Za-z0-9_-]", "_", stem).strip("_")
            if clean:
                return clean[:40]
        netloc_clean = re.sub(r"[^A-Za-z0-9_-]", "_", parsed.netloc).strip("_")
        if netloc_clean:
            return f"{netloc_clean[:20]}_job"
    except Exception:
        pass
    return "url_job"


def prepare_source_url_job(
    *,
    source_url: str,
    base_dir: Path,
    job_id: str | None,
    output_path: Path | None,
    source_language: str,
    target_language: str,
    resume: bool = False,
) -> tuple[Path, str, str, Path, bool]:
    """Validate URL, resolve job_id/paths, check resume/overwrite rules, and prepare manifest.

    Returns:
        (job_dir, job_id, normalized_url, target_input_path, skip_download)
    """
    normalized_url = validate_source_url(source_url)

    if not job_id:
        jid = derive_candidate_job_id(normalized_url)
    else:
        jid = job_id

    # Sanitize job id
    jid = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", jid).strip(" .")
    jid = re.sub(r"\s+", "_", jid)
    if not jid or set(jid) <= {".", "_"}:
        jid = "url_job"
    if len(jid) > 96:
        jid = jid[:96].rstrip(" ._")

    job_dir = v2manifest.job_dir_for(base_dir, jid)
    uploads_dir = base_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    target_input_path = uploads_dir / f"{jid}.mp4"

    manifest_file = v2manifest.manifest_path(job_dir)
    if manifest_file.exists():
        manifest = v2manifest.load_manifest(job_dir)
        recorded_url = getattr(manifest, "source_url", None)
        if recorded_url and recorded_url != normalized_url:
            raise ConfigurationError(
                f"Job '{jid}' already exists with a different source URL "
                f"({redact_url(recorded_url)} != {redact_url(normalized_url)}). "
                f"Refusing to overwrite existing job."
            )

        existing_input = Path(manifest.input_path) if manifest.input_path else target_input_path
        if not existing_input.is_absolute():
            existing_input = (Path.cwd() / existing_input).resolve()

        if resume or manifest.completed_stages:
            if not existing_input.exists():
                raise InputMediaError(
                    f"Job '{jid}' source media file is missing ({existing_input}). Please submit the job again."
                )
            try:
                probe_media(existing_input)
            except Exception as probe_err:
                raise InputMediaError(
                    f"Job '{jid}' source media file failed media probe check: {probe_err}. Please submit the job again."
                ) from probe_err

            logger.info("Job %s source media exists and verified; skipping download on resume", jid)
            return job_dir, jid, normalized_url, existing_input, True

        if existing_input.exists():
            try:
                probe_media(existing_input)
                return job_dir, jid, normalized_url, existing_input, True
            except Exception:
                pass
    else:
        resolved_out = output_path or (target_input_path.parent / f"{target_input_path.stem}_dubbed.mp4")
        v2manifest.create_job(
            base_dir,
            job_id=jid,
            input_path=target_input_path,
            output_path=resolved_out,
            source_url=normalized_url,
            source_language=source_language,
            target_language=target_language,
        )

    return job_dir, jid, normalized_url, target_input_path, False


def execute_source_download(
    *,
    normalized_url: str,
    target_input_path: Path,
    job_dir: Path,
    job_id: str,
    cancel_token: CancellationToken | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    runner: Any | None = None,
    emit_event_fn: Callable[[str, dict[str, Any]], None] | None = None,
    cookies_path: str | Path | None = None,
    cookies_from_browser: str | None = None,
) -> Path:
    """Download source video, compute sha256, update manifest, and handle failure states."""
    if emit_event_fn:
        emit_event_fn(
            job_id,
            {
                "type": "download_started",
                "job_id": job_id,
                "url": redact_url(normalized_url),
            },
        )

    manifest = v2manifest.load_manifest(job_dir)
    manifest.status = PipelineState.DOWNLOADING.value
    v2manifest.save_manifest(job_dir, manifest)

    try:
        final_input = download_media_url(
            normalized_url,
            target_input_path,
            job_id=job_id,
            cancel_token=cancel_token,
            timeout=timeout,
            runner=runner,
            cookies_path=cookies_path,
            cookies_from_browser=cookies_from_browser,
        )

        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = PipelineState.SOURCE_READY.value
        manifest.input_path = str(final_input)
        manifest.input_sha256 = v2manifest.sha256_file(final_input)
        manifest.source_url = normalized_url
        v2manifest.save_manifest(job_dir, manifest)

        if emit_event_fn:
            emit_event_fn(
                job_id,
                {
                    "type": "download_completed",
                    "job_id": job_id,
                    "path": str(final_input),
                },
            )
        return final_input

    except JobCancelledError:
        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = "CANCELLED"
        manifest.error = "Download cancelled by user"
        manifest.completed_stages = []
        v2manifest.save_manifest(job_dir, manifest)
        raise

    except Exception as exc:
        scrubbed = scrub_text(str(exc))
        manifest = v2manifest.load_manifest(job_dir)
        manifest.status = PipelineState.FAILED.value
        manifest.failed_stage = PipelineState.SOURCE_READY.value
        manifest.error = scrubbed
        manifest.failure = to_failure_dict(exc)
        manifest.completed_stages = []
        v2manifest.save_manifest(job_dir, manifest)

        if emit_event_fn:
            emit_event_fn(
                job_id,
                {
                    "type": "job_failed",
                    "job_id": job_id,
                    "error": scrubbed,
                },
            )
        if isinstance(exc, MediaDownloadError):
            raise
        raise MediaDownloadError(scrubbed) from exc
