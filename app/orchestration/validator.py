"""Offline read-only job integrity validator (PLAN Phase 4 Part B).

Inspects a job directory and its manifest on disk to report integrity issues
without mutating anything, touching the network, or invoking models.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.domain.enums import STAGE_ORDER, PipelineState
from app.orchestration.manifest import load_manifest, manifest_path, sha256_file


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class ValidationReport:
    ok: bool
    checks: tuple[CheckResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in self.checks],
        }


def validate_job_dir(job_dir: Path) -> ValidationReport:
    """Inspect a job directory and return an integrity validation report.

    Checks:
        1. manifest_exists
        2. manifest_parses
        3. manifest_job_id_matches_dir
        4. input_path_set
        5. input_file_exists
        6. input_sha256_matches
        7. output_path_set_when_completed
        8. output_file_exists_when_completed
        9. completed_stages_valid
        10. failed_stage_valid
        11. failure_dict_shape
    """
    job_dir = Path(job_dir)
    checks: list[CheckResult] = []

    # 1. manifest_exists
    m_path = manifest_path(job_dir)
    if m_path.is_file():
        checks.append(CheckResult("manifest_exists", ok=True))
    else:
        checks.append(CheckResult("manifest_exists", ok=False, detail=f"manifest.json not found: {m_path}"))

    # 2. manifest_parses
    manifest = None
    try:
        manifest = load_manifest(job_dir)
        checks.append(CheckResult("manifest_parses", ok=True))
    except Exception as exc:
        checks.append(CheckResult("manifest_parses", ok=False, detail=f"{type(exc).__name__}: {exc}"))

    if manifest is None:
        remaining_checks = (
            "manifest_job_id_matches_dir",
            "input_path_set",
            "input_file_exists",
            "input_sha256_matches",
            "output_path_set_when_completed",
            "output_file_exists_when_completed",
            "completed_stages_valid",
            "failed_stage_valid",
            "failure_dict_shape",
        )
        for name in remaining_checks:
            checks.append(CheckResult(name, ok=False, detail="manifest not loaded"))
        return ValidationReport(ok=False, checks=tuple(checks))

    # 3. manifest_job_id_matches_dir
    if manifest.job_id == job_dir.name:
        checks.append(CheckResult("manifest_job_id_matches_dir", ok=True))
    else:
        checks.append(
            CheckResult(
                "manifest_job_id_matches_dir",
                ok=False,
                detail=f"manifest job_id {manifest.job_id!r} does not match directory name {job_dir.name!r}",
            )
        )

    # 4. input_path_set
    input_path_str = str(manifest.input_path or "").strip()
    if bool(input_path_str):
        checks.append(CheckResult("input_path_set", ok=True))
    else:
        checks.append(CheckResult("input_path_set", ok=False, detail="input_path is empty"))

    # 5. input_file_exists
    input_file_exists = False
    if input_path_str:
        p_in = Path(manifest.input_path)
        if p_in.is_file():
            input_file_exists = True
            checks.append(CheckResult("input_file_exists", ok=True))
        else:
            checks.append(CheckResult("input_file_exists", ok=False, detail=f"input file does not exist: {p_in}"))
    else:
        checks.append(CheckResult("input_file_exists", ok=False, detail="input_path not set"))

    # 6. input_sha256_matches
    input_sha256_str = str(manifest.input_sha256 or "").strip()
    if not input_sha256_str:
        checks.append(CheckResult("input_sha256_matches", ok=True, detail="input_sha256 not set (skipped)"))
    elif not input_file_exists:
        checks.append(
            CheckResult("input_sha256_matches", ok=False, detail="input file does not exist to verify sha256")
        )
    else:
        try:
            actual_sha = sha256_file(Path(manifest.input_path))
            if actual_sha.lower() == input_sha256_str.lower():
                checks.append(CheckResult("input_sha256_matches", ok=True))
            else:
                checks.append(
                    CheckResult(
                        "input_sha256_matches",
                        ok=False,
                        detail=f"sha256 mismatch: expected {input_sha256_str}, got {actual_sha}",
                    )
                )
        except Exception as exc:
            checks.append(
                CheckResult(
                    "input_sha256_matches",
                    ok=False,
                    detail=f"error calculating sha256: {type(exc).__name__}: {exc}",
                )
            )

    # 7. output_path_set_when_completed
    output_path_str = str(manifest.output_path or "").strip()
    is_completed = manifest.status == PipelineState.COMPLETED.value
    if is_completed:
        if bool(output_path_str):
            checks.append(CheckResult("output_path_set_when_completed", ok=True))
        else:
            checks.append(
                CheckResult("output_path_set_when_completed", ok=False, detail="output_path is empty for COMPLETED job")
            )
    else:
        checks.append(CheckResult("output_path_set_when_completed", ok=True, detail="not completed"))

    # 8. output_file_exists_when_completed
    if is_completed:
        if output_path_str:
            p_out = Path(manifest.output_path)
            if p_out.is_file():
                checks.append(CheckResult("output_file_exists_when_completed", ok=True))
            else:
                checks.append(
                    CheckResult(
                        "output_file_exists_when_completed",
                        ok=False,
                        detail=f"output file does not exist: {p_out}",
                    )
                )
        else:
            checks.append(CheckResult("output_file_exists_when_completed", ok=False, detail="output_path not set"))
    else:
        checks.append(CheckResult("output_file_exists_when_completed", ok=True, detail="not completed"))

    # 9. completed_stages_valid
    valid_states = {s.value for s in PipelineState}
    invalid_stages = [s for s in manifest.completed_stages if s not in valid_states]
    if invalid_stages:
        checks.append(
            CheckResult(
                "completed_stages_valid",
                ok=False,
                detail=f"invalid stages: {', '.join(invalid_stages)}",
            )
        )
    else:
        stage_order_values = [s.value for s in STAGE_ORDER]
        order_iter = iter(stage_order_values)
        is_subseq = True
        for stage in manifest.completed_stages:
            if stage not in order_iter:
                is_subseq = False
                break
        if is_subseq:
            checks.append(CheckResult("completed_stages_valid", ok=True))
        else:
            checks.append(
                CheckResult(
                    "completed_stages_valid",
                    ok=False,
                    detail=f"completed_stages {manifest.completed_stages} does not follow STAGE_ORDER sequence",
                )
            )

    # 9b. skipped_stages_valid (mode-specific skipped stages, e.g. live_translate)
    skipped_stages = list(getattr(manifest, "skipped_stages", []) or [])
    invalid_skipped = [s for s in skipped_stages if s not in valid_states]
    overlap = sorted(set(skipped_stages) & set(manifest.completed_stages))
    if invalid_skipped:
        checks.append(
            CheckResult(
                "skipped_stages_valid",
                ok=False,
                detail=f"invalid skipped_stages: {', '.join(invalid_skipped)}",
            )
        )
    elif overlap:
        checks.append(
            CheckResult(
                "skipped_stages_valid",
                ok=False,
                detail=f"stages both completed and skipped: {', '.join(overlap)}",
            )
        )
    else:
        checks.append(CheckResult("skipped_stages_valid", ok=True))

    # 9c. mode_artifacts_valid
    pipeline_mode = str((manifest.params or {}).get("pipeline_mode") or "regular").strip().lower()
    if pipeline_mode == "live_translate" and is_completed:
        live_rel = manifest.artifacts.get("live_translated_audio")
        if not live_rel:
            checks.append(
                CheckResult(
                    "mode_artifacts_valid",
                    ok=False,
                    detail="live_translate COMPLETED job missing live_translated_audio artifact",
                )
            )
        elif not (job_dir / live_rel).is_file():
            checks.append(
                CheckResult(
                    "mode_artifacts_valid",
                    ok=False,
                    detail=f"live_translated_audio file missing: {job_dir / live_rel}",
                )
            )
        else:
            checks.append(CheckResult("mode_artifacts_valid", ok=True))
    else:
        checks.append(CheckResult("mode_artifacts_valid", ok=True))

    # 10. failed_stage_valid
    if manifest.failed_stage is None or manifest.failed_stage in valid_states:
        checks.append(CheckResult("failed_stage_valid", ok=True))
    else:
        checks.append(
            CheckResult(
                "failed_stage_valid",
                ok=False,
                detail=f"invalid failed_stage: {manifest.failed_stage!r}",
            )
        )

    # 11. failure_dict_shape
    if manifest.failure is None:
        checks.append(CheckResult("failure_dict_shape", ok=True, detail="no failure recorded"))
    elif not isinstance(manifest.failure, dict):
        checks.append(
            CheckResult(
                "failure_dict_shape",
                ok=False,
                detail=f"failure is not a dict: {type(manifest.failure).__name__}",
            )
        )
    else:
        expected_keys = {"code", "retryable", "suggested_actions", "message"}
        actual_keys = set(manifest.failure.keys())
        if actual_keys != expected_keys:
            checks.append(
                CheckResult(
                    "failure_dict_shape",
                    ok=False,
                    detail=f"failure keys mismatch: expected {sorted(expected_keys)}, got {sorted(actual_keys)}",
                )
            )
        else:
            code_val = manifest.failure["code"]
            retryable_val = manifest.failure["retryable"]
            actions_val = manifest.failure["suggested_actions"]
            message_val = manifest.failure["message"]

            type_errors = []
            if not isinstance(code_val, str):
                type_errors.append(f"code is {type(code_val).__name__}, expected str")
            if not isinstance(retryable_val, bool):
                type_errors.append(f"retryable is {type(retryable_val).__name__}, expected bool")
            if not (isinstance(actions_val, (list, tuple)) and all(isinstance(a, str) for a in actions_val)):
                type_errors.append("suggested_actions must be list or tuple of str")
            if not isinstance(message_val, str):
                type_errors.append(f"message is {type(message_val).__name__}, expected str")

            if type_errors:
                checks.append(
                    CheckResult(
                        "failure_dict_shape",
                        ok=False,
                        detail="; ".join(type_errors),
                    )
                )
            else:
                checks.append(CheckResult("failure_dict_shape", ok=True))

    report_ok = all(c.ok for c in checks)
    return ValidationReport(ok=report_ok, checks=tuple(checks))
