"""Re-run an existing job with different parameters, reusing what it already did.

The pipeline caches whole stages in ``manifest.completed_stages``, and
``run_stages`` skips any stage that cache says is done. That makes a plain
``--resume`` cheap but blind: swap ``--target-lang`` from ``fa`` to ``es`` on a
finished job and the cache happily hands back the Persian translation, because
nothing in the manifest records *which parameters produced it*.

This module supplies the missing half:

* :data:`RERUN_PARAM_STAGE` — for each parameter, the **earliest** stage whose
  output that parameter can influence. ``source_language`` feeds transcription,
  ``target_language`` feeds translation, ``voice`` is first consumed by TTS, and
  the dB / vocal-removal knobs are only read by the mixer.
* :func:`plan_rerun` — compare the parameters a job was recorded with against a
  set of overrides and pick the single stage to re-run from.
* :func:`invalidate_stage_artifacts` — delete the files the re-run will
  recompute. :func:`app.orchestration.runner.prune_stages` only rewrites
  ``completed_stages``; without deleting the files, ``h_aligned`` would happily
  reuse a ``target-transcript.json`` transcribed from the *previous* target
  language's audio, and ``h_rendered`` would mux a stale ``mix/mixed.wav``.
* :func:`reset_project_derived` — clear the per-segment fields that downstream
  stages read, and restamp ``project.target_language`` so the translator is not
  asked for the language it produced last time.

``project.json``, ``transcript/words.json`` and ``source/audio.wav`` are never
touched: the segmentation and the source timeline survive every re-run.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.domain.enums import STAGE_ORDER, PipelineState, SegmentStatus
from app.domain.models import DubbingProject
from app.errors import ConfigurationError
from app.orchestration.model_catalog import LIVE_STT_HAS_WORD_TIMESTAMPS

logger = logging.getLogger("app.orchestration.rerun")

VALID_PIPELINE_MODES: tuple[str, ...] = ("regular", "live_segmented", "live_translate")

#: Parameters that do not apply to each pipeline mode. When supplied on a
#: mode where they are inapplicable, they are ignored (not persisted as active
#: overrides) and reported in ``RerunPlan.ignored_params``.
MODE_INAPPLICABLE_PARAMS: dict[str, frozenset[str]] = {
    "regular": frozenset({"gemini_model"}),
    "live_segmented": frozenset({"gemini_model", "tts_strategy"}),
    "live_translate": frozenset(
        {
            "tts_strategy",
            "transcribe_model",
            "translation_model",
            "repair_model",
            "tts_model",
            "gender",
        }
    ),
}


def _stage_index(stage: str) -> int:
    return [s.value for s in STAGE_ORDER].index(str(stage).upper())


def _earliest(stages: list[str]) -> str:
    """The stage furthest upstream in the list."""
    return min(stages, key=_stage_index)


#: Parameter -> earliest stage that reads it. Only parameters listed here may be
#: overridden on a re-run; anything else is either fixed for the job's lifetime
#: (the input file) or not re-derivable from a later stage.
RERUN_PARAM_STAGE: dict[str, str] = {
    # -- pipeline mode ----------------------------------------------------
    "pipeline_mode": PipelineState.TRANSCRIBED.value,
    # -- transcription ----------------------------------------------------
    "source_language": PipelineState.TRANSCRIBED.value,
    "transcribe_model": PipelineState.TRANSCRIBED.value,
    # -- segmentation & content classification ---------------------------
    "context": PipelineState.SEGMENTED.value,
    # -- translation ------------------------------------------------------
    "target_language": PipelineState.TRANSLATED.value,
    "translation_model": PipelineState.TRANSLATED.value,
    "repair_model": PipelineState.TRANSLATED.value,
    # -- synthesis --------------------------------------------------------
    "voice": PipelineState.TTS_PARTIAL.value,
    "gender": PipelineState.TTS_PARTIAL.value,
    "tts_strategy": PipelineState.TTS_PARTIAL.value,
    "tts_model": PipelineState.TTS_PARTIAL.value,
    "gemini_model": PipelineState.MIXED.value,
    # -- mixing -----------------------------------------------------------
    "bed_db": PipelineState.MIXED.value,
    "dialogue_db": PipelineState.MIXED.value,
    "vocal_removal": PipelineState.MIXED.value,
    "mute_speech": PipelineState.MIXED.value,
    # -- render -----------------------------------------------------------
    "output_path": PipelineState.RENDERED.value,
}

#: Order used for error messages and for the UI's override list.
RERUNNABLE_PARAMS: tuple[str, ...] = tuple(RERUN_PARAM_STAGE)

#: Parameters whose value is a number, so "3" and "3.0" are the same request.
_NUMERIC_PARAMS = frozenset({"bed_db", "dialogue_db"})
#: Parameters whose value is a flag, so `False` is a real override, not "absent".
_BOOL_PARAMS = frozenset({"mute_speech"})


def normalize_param(name: str, value: Any) -> Any:
    """Collapse the spelling differences an override can arrive with.

    The same request reaches us as ``"es"`` from the browser, ``"ES"`` from a
    CLI user and ``" es "`` from a copy-paste. Those must compare equal, or
    every re-run would look like a change and re-translate the whole script.
    """
    if value is None:
        return None
    if name in _BOOL_PARAMS:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    if name in _NUMERIC_PARAMS:
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value)
    text = str(value).strip()
    # Language codes and voice ids are matched case-insensitively downstream
    # (app/voice.py lowercases before lookup), so compare them that way too.
    return text.lower() if name in {"target_language", "source_language", "voice", "gender", "pipeline_mode"} else text


def _mode_transition_stage(old_mode: str, new_mode: str) -> str:
    """Earliest stage to invalidate when switching between pipeline modes.

    Handles all 6 directed transitions:
    - regular <-> live_segmented:
        restarts at TTS_PARTIAL when both share batch STT;
        restarts at TRANSCRIBED when live STT supplies word timestamps.
    - any transition to/from live_translate:
        restarts at TRANSCRIBED and invalidates incompatible artifacts.
    """
    src = (old_mode or "regular").strip().lower()
    dst = (new_mode or "regular").strip().lower()
    if src == dst:
        return PipelineState.MIXED.value if dst == "live_translate" else PipelineState.TTS_PARTIAL.value
    if src == "live_translate" or dst == "live_translate":
        return PipelineState.TRANSCRIBED.value
    # regular <-> live_segmented
    if not LIVE_STT_HAS_WORD_TIMESTAMPS:
        return PipelineState.TTS_PARTIAL.value
    return PipelineState.TRANSCRIBED.value


def request_params(
    *,
    source_language: str,
    target_language: str,
    voice: str,
    gender: str,
    context: str,
    tts_strategy: str,
    bed_db: float,
    dialogue_db: float,
    vocal_removal: str,
    mute_speech: bool,
    output_path: Any,
    pipeline_mode: str = "regular",
    gemini_model: Any = None,
    translation_model: Any = None,
    transcribe_model: Any = None,
    tts_model: Any = None,
    repair_model: Any = None,
) -> dict[str, Any]:
    """Snapshot the re-runnable parameters of a request for the manifest."""
    mode = (pipeline_mode or "regular").strip().lower()
    params: dict[str, Any] = {
        "pipeline_mode": mode,
        "source_language": source_language,
        "target_language": target_language,
        "voice": voice,
        "gender": gender,
        "context": context,
        "tts_strategy": tts_strategy,
        "bed_db": float(bed_db),
        "dialogue_db": float(dialogue_db),
        "vocal_removal": vocal_removal,
        "mute_speech": bool(mute_speech),
        "output_path": str(output_path) if output_path else "",
    }
    for name, value in (
        ("gemini_model", gemini_model),
        ("translation_model", translation_model),
        ("transcribe_model", transcribe_model),
        ("tts_model", tts_model),
        ("repair_model", repair_model),
    ):
        if value:
            params[name] = str(value)
    return params


def context_params(ctx: Any) -> dict[str, Any]:
    """Snapshot the re-runnable parameters of a live :class:`StudioContext`.

    Reads ``ctx.voice_request`` rather than ``ctx.voice``: the pipeline swaps
    ``ctx.voice`` for a context-matched profile inside ``h_segmented``, and
    speaker detection may replace it in ``h_source_ready``. The *request* is
    what the user typed and what the next re-run compares against.
    """
    return request_params(
        pipeline_mode=getattr(ctx, "pipeline_mode", "regular") or "regular",
        source_language=ctx.source_language,
        target_language=ctx.target_language,
        voice=getattr(ctx, "voice_request", "") or getattr(ctx.voice, "id", ""),
        gender=ctx.gender,
        context=ctx.context,
        tts_strategy=ctx.tts_strategy,
        bed_db=ctx.bed_db,
        dialogue_db=ctx.dialogue_db,
        vocal_removal=ctx.vocal_removal,
        mute_speech=ctx.mute_speech,
        output_path=ctx.final_destination,
        gemini_model=getattr(ctx, "gemini_model", None),
        translation_model=getattr(ctx, "translation_model", None),
        transcribe_model=getattr(ctx, "transcribe_model", None),
        tts_model=getattr(ctx, "tts_model", None),
        repair_model=getattr(ctx, "repair_model", None),
    )


def manifest_params(manifest: Any) -> dict[str, Any]:
    """The parameters a job was last run with, best effort.

    Manifests written before the ``params`` field existed carry only the
    languages and the output path. Reconstructing those keeps a re-run that
    changes *only* the voice from being reported as "everything changed", while
    still treating the unrecorded parameters as genuinely unknown.
    """
    if getattr(manifest, "params", None):
        return dict(manifest.params)
    return {
        "source_language": getattr(manifest, "source_language", ""),
        "target_language": getattr(manifest, "target_language", ""),
        "output_path": getattr(manifest, "output_path", ""),
    }


@dataclass
class RerunPlan:
    """What a re-run will do, before it touches anything."""

    stage: str
    merged: dict[str, Any]
    changed: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    reused_stages: list[str] = field(default_factory=list)
    #: Filled in by the caller once it has deleted them; kept on the plan so
    #: the API response and the SSE event report the same thing.
    invalidated_artifacts: list[str] = field(default_factory=list)
    ignored_params: list[str] = field(default_factory=list)
    ignored_from_stage: bool = False
    """True when the caller asked for a *later* stage than a change required.

    The derived stage always wins. Re-running from MIXED after changing the
    target language would keep the old translation and silently produce a
    Persian video labelled as Spanish, which is the exact failure this feature
    exists to prevent.
    """

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_stage": self.stage,
            "changed": {k: {"from": b, "to": a} for k, (b, a) in self.changed.items()},
            "reused_stages": list(self.reused_stages),
            "invalidated_artifacts": list(self.invalidated_artifacts),
            "ignored_params": list(self.ignored_params),
            "ignored_from_stage": self.ignored_from_stage,
        }


def plan_rerun(
    recorded: dict[str, Any],
    overrides: dict[str, Any],
    *,
    from_stage: str | None = None,
) -> RerunPlan:
    """Decide the single stage to re-run from. Pure: no I/O, no mutation.

    Raises :class:`ConfigurationError` when nothing would actually change —
    a re-run that re-derives every stage it is about to invalidate spends real
    API money to produce the same file, so it has to be asked for explicitly
    with ``from_stage``.
    """
    unknown = sorted(k for k in overrides if k not in RERUN_PARAM_STAGE)
    if unknown:
        raise ConfigurationError(
            f"cannot re-run with {', '.join(unknown)} (re-runnable: {', '.join(RERUNNABLE_PARAMS)})"
        )

    # `None` means "not supplied", which is different from "set it to nothing".
    supplied = {k: v for k, v in overrides.items() if v is not None}
    if not supplied and not from_stage:
        raise ConfigurationError(
            f"re-run needs at least one changed parameter ({', '.join(RERUNNABLE_PARAMS)}) or an explicit from_stage"
        )

    old_mode = str(recorded.get("pipeline_mode") or "regular").strip().lower()
    new_mode = str(supplied.get("pipeline_mode") or old_mode).strip().lower()
    if new_mode not in VALID_PIPELINE_MODES:
        raise ConfigurationError(f"unknown pipeline_mode {new_mode!r} (valid: {', '.join(VALID_PIPELINE_MODES)})")

    inapplicable = MODE_INAPPLICABLE_PARAMS.get(new_mode, frozenset())
    ignored_params = sorted(k for k in supplied if k in inapplicable)
    effective_supplied = {k: v for k, v in supplied.items() if k not in inapplicable}

    merged = dict(recorded)
    merged.update(effective_supplied)
    merged["pipeline_mode"] = new_mode

    changed: dict[str, tuple[Any, Any]] = {}
    for name, after in effective_supplied.items():
        before = recorded.get(name)
        if name == "pipeline_mode" and before is None:
            before = "regular"
        if normalize_param(name, before) != normalize_param(name, after):
            changed[name] = (before, after)

    def _stage_for_change(param_name: str) -> str:
        if param_name == "pipeline_mode":
            return _mode_transition_stage(old_mode, new_mode)
        if new_mode == "live_translate":
            # Inside live_translate, audio synthesis happens in MIXED; only
            # output_path stays at RENDERED.
            if param_name == "output_path":
                return PipelineState.RENDERED.value
            return PipelineState.MIXED.value
        return RERUN_PARAM_STAGE[param_name]

    derived = _earliest([_stage_for_change(n) for n in changed]) if changed else None

    if not changed and not from_stage:
        same = ", ".join(f"{n} (already {normalize_param(n, v)!r})" for n, v in sorted(supplied.items()))
        raise ConfigurationError(f"nothing to re-run: {same}. Pass from_stage to force a re-run anyway.")

    ignored = False
    if from_stage:
        requested = str(from_stage).upper()
        # FAILED is a status, not a stage, so it is not in STAGE_ORDER and has to
        # be rejected before the membership check below.
        if requested in (PipelineState.COMPLETED.value, PipelineState.FAILED.value):
            raise ConfigurationError(f"cannot re-run from {requested}")
        if requested not in [s.value for s in STAGE_ORDER]:
            raise ConfigurationError(f"unknown stage {from_stage!r} (known: {[s.value for s in STAGE_ORDER]})")
        # Fail closed: never honour a start stage that skips a change.
        if derived and _stage_index(derived) < _stage_index(requested):
            ignored = True
            stage = derived
            logger.warning(
                "from_stage=%s is later than %s required by %s; re-running from %s instead",
                requested,
                derived,
                ", ".join(sorted(changed)),
                derived,
            )
        else:
            stage = requested
    else:
        stage = derived or PipelineState.SOURCE_READY.value

    reused = [s.value for s in STAGE_ORDER[: _stage_index(stage)]]
    return RerunPlan(
        stage=stage,
        merged=merged,
        changed=changed,
        reused_stages=reused,
        ignored_params=ignored_params,
        ignored_from_stage=ignored,
    )


# --------------------------------------------------------------------------
# Artifact invalidation
# --------------------------------------------------------------------------
#: The segment list and the immutable source timeline. Never a stage artifact
#: (several stages rewrite it) but always required, so it is named separately.
PROJECT_ARTIFACT = "project.json"

# Everything each stage derives, relative to the job dir. `project.json` is
# absent on purpose: it carries the segment list and the immutable source
# timeline, and every re-run needs it. `source/` and `transcript/words.json`
# are absent for the same reason.
_STAGE_ARTIFACTS: dict[str, tuple[str, ...]] = {
    PipelineState.SOURCE_READY.value: ("source/audio.wav",),
    PipelineState.TRANSCRIBED.value: ("transcript/words.json",),
    PipelineState.SEGMENTED.value: ("transcript/segments.json",),
    PipelineState.TRANSLATED.value: ("translation/translation.json",),
    PipelineState.TTS_PARTIAL.value: ("tts",),
    PipelineState.ALIGNED.value: ("alignment",),
    PipelineState.TIMED.value: ("mix",),
    PipelineState.MIXED.value: ("mix",),
    PipelineState.RENDERED.value: ("output/final.mp4",),
    PipelineState.COMPLETED.value: ("output/final.mp4",),
}


def stage_artifact_paths(job_dir: Path, stage: str | PipelineState) -> list[Path]:
    """Every path ``stage`` and everything after it derives, in stage order.

    Returns duplicates-free existing-or-not paths; the caller decides whether
    to delete them (:func:`invalidate_stage_artifacts`) or just report them
    (:func:`StudioApplication.preview_rerun`).
    """
    return _paths_for(job_dir, range(_stage_index(_name(stage)), len(STAGE_ORDER)))


def kept_artifact_paths(job_dir: Path, stage: str | PipelineState) -> list[Path]:
    """Every path the stages *before* ``stage`` derive — the reusable half.

    The mirror image of :func:`stage_artifact_paths`, and what a duplicate needs:
    copying the downstream artifacts only to delete them again would waste the
    copy and the disk. `project.json` is always included — it carries the
    segment list and the immutable source timeline, so every job needs it.
    """
    paths = _paths_for(job_dir, range(0, _stage_index(_name(stage))))
    seen = {p.relative_to(Path(job_dir)).as_posix() for p in paths}
    if PROJECT_ARTIFACT not in seen:
        paths.append(Path(job_dir) / PROJECT_ARTIFACT)
    return paths


def _name(stage: str | PipelineState) -> str:
    return stage.value if isinstance(stage, PipelineState) else str(stage).upper()


def _paths_for(job_dir: Path, indexes: range) -> list[Path]:
    job_dir = Path(job_dir)
    seen: set[str] = set()
    paths: list[Path] = []
    for i in indexes:
        for rel in _STAGE_ARTIFACTS.get(STAGE_ORDER[i].value, ()):
            if rel not in seen:
                seen.add(rel)
                paths.append(job_dir / rel)
    return paths


def _drop(path: Path) -> bool:
    """Delete a file or a whole directory. Missing paths are not an error."""
    try:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            return False
    except OSError as exc:
        logger.warning("Could not invalidate %s: %s", path, exc)
        return False
    return True


def invalidate_stage_artifacts(job_dir: Path, stage: str | PipelineState) -> list[str]:
    """Delete the artifacts of ``stage`` and everything after it.

    Un-marking a stage is not enough. ``h_aligned`` reloads
    ``alignment/target-transcript.json`` when it exists and ``h_timed`` reuses
    ``mix/segment-timing.json``, so a re-run into a new target language would
    align the new audio against the old language's words.
    """
    job_dir = Path(job_dir)
    deleted: list[str] = []
    for path in stage_artifact_paths(job_dir, stage):
        if _drop(path):
            deleted.append(path.relative_to(job_dir).as_posix())
    if deleted:
        logger.info("Invalidated %d artifact(s) from %s: %s", len(deleted), stage, ", ".join(deleted))
    return deleted


def reset_project_derived(
    project: DubbingProject, stage: str | PipelineState, *, target_language: str | None = None
) -> list[str]:
    """Clear the per-segment fields the re-run recomputes, and restamp the language.

    How much is cleared depends on the stage: re-running from ``TTS_PARTIAL``
    keeps ``target_text`` (the translation is still valid — only the voice
    changed), while re-running from ``TRANSLATED`` discards it, because
    ``TRANSLATED`` is still marked complete and so will not be revisited.
    """
    start = _stage_index(stage.value if isinstance(stage, PipelineState) else stage)
    retranslate = start <= _stage_index(PipelineState.TRANSLATED.value)
    resynthesise = start <= _stage_index(PipelineState.TTS_PARTIAL.value)

    cleared: list[str] = []
    for seg in project.segments:
        if retranslate:
            seg.target_text = None
            seg.status = SegmentStatus.TRANSCRIBED
        if resynthesise:
            seg.generated_audio_path = None
            seg.target_audio_start_ms = None
            seg.target_audio_end_ms = None
            seg.alignment_confidence = None
            if not retranslate:
                seg.status = SegmentStatus.TRANSLATED
        cleared.append(seg.id)

    if target_language and target_language != project.target_language:
        project.target_language = target_language
    return cleared
