# youtube-dub — Review Remediation Plan

Source material: Deep Engineering Review (code, architecture, tests, security)
and UI/UX Review (Web Studio interface), both conducted against the current
codebase (`--mode studio` as the default/primary pipeline). This file tracks
findings as actionable work items, grouped by phase and priority. It is a
companion to `PLAN.md` (original build plan), not a replacement — treat this
as the "what to fix now that it's built" document.

Each item includes: current problem, why it matters, proposed fix, and a
rough effort/risk size (S/M/L) to help with sequencing.

---

## How to use this file

- Work top to bottom within each phase. Phases are ordered so that later
  phases build on stability established earlier (fix real bugs → harden
  tests → close resilience gaps → reduce duplication → resolve architecture
  duality → UI fixes can happen in parallel at any point, they're isolated).
- Check off items as `[x]` when done. Leave a one-line note with the commit/PR
  if useful for future reference.
- Items marked **(judgment call)** are optional design preferences, not
  clearly-justified bugs — decide deliberately rather than defaulting to yes.

---

## Phase 1 — Confirmed Bugs (do first; low risk, high value)

- [ ] **1.1 Fix `TypeError` crash in vocal separation**
  `app/media/separation.py` calls `SubprocessManager.run_tracked(cmd, check=False)`.
  `run_tracked`'s `**kwargs` pass straight into `subprocess.Popen(...)`, which
  does not accept a `check` argument — reproduced directly, raises
  `TypeError: Popen.__init__() got an unexpected keyword argument 'check'`.
  Any real Demucs invocation (`--vocal-removal demucs` or `auto` with Demucs
  installed) crashes instead of failing gracefully.
  **Fix:** drop `check=False` from the call (the caller already checks
  `.returncode` itself), or add explicit `check` handling inside
  `run_tracked`. **Size: S.**

- [ ] **1.2 Add missing module-level imports for names used only in annotations**
  `Sequence` and/or `ApiKeyPool` are referenced in function signatures but
  only imported inside the function body in `app/voice.py` (2 functions),
  `app/content_classifier.py` (2 functions), and `app/orchestration/runner.py`
  (`Sequence` at line ~182, `DubbingSegment` inside `h_timed`). Also
  `app/cli.py` uses `NoReturn` in a return annotation without importing it.
  These currently don't crash only because nothing forces eager annotation
  evaluation — but `typing.get_type_hints()`, doc generators, or IDE tooling
  will `NameError`. **Fix:** move `from typing import Sequence` /
  `from app.keys import ApiKeyPool` / `from typing import NoReturn` to module
  scope in all affected files. **Size: S.**

- [ ] **1.3 Run `pyflakes`/`ruff check --select F` across `app/` and clean up findings**
  Beyond 1.1/1.2, pyflakes found ~20 additional real issues: unused imports
  (`VOICE_PROFILES`, `plan_project`, `calculate_rtf`, others across
  `mixing.py`, `metrics.py`, `ffmpeg.py`, `gemini.py`, `models.py`,
  `pipeline.py`, `process_manager.py`, `media/onset.py`, `media/timing.py`,
  `media/separation.py`, `studio/application.py`, `studio/__main__.py`,
  `studio/server.py`), a redundant re-import of `JobCancelledError` in
  `runner.py` (shadows the module-level import), unused locals `audio` and
  `mixed` in `runner.py` (verify these aren't masking a forgotten step before
  deleting), and a dead `nonlocal cur` declaration in
  `app/transcription/segmentation.py` where `cur` is never assigned.
  **Fix:** mechanical cleanup, file by file. Double-check the two unused
  locals in `runner.py` aren't hiding a real omitted step before removing.
  **Size: S–M** (mechanical but touches many files).

- [ ] **1.4 Fix README inaccuracies**
  README states "Python 3.8+"; actual requirement (`pyproject.toml`,
  `AGENTS.md`) is 3.11+. README also lists "No resume after session loss"
  under Limitations while the same doc documents `--resume`/`--job-dir` in
  detail — direct self-contradiction. Also update the stale `--tts tone`
  reference and add the missing `TIMED` stage to the pipeline description.
  **Fix:** correct the version string, remove/rewrite the resume limitation,
  align pipeline stage list with `STAGE_ORDER` in `app/domain/enums.py`.
  **Size: S.**

---

## Phase 2 — Test Suite Hardening

- [x] **2.1 Add `tests/conftest.py` for environment isolation**
  Currently `pytest -m "not integration"` produces 12 failures + 19 errors
  without `GOOGLE_API_KEY` set in the environment (confirmed by running it);
  with a dummy key set, all 351 tests pass. There is no `conftest.py`
  anywhere in `tests/`. `load_config()` already supports an `env:
  Mapping[str, str] | None` parameter for injection — tests just don't use
  it. **Fix:** add an autouse fixture that either monkeypatches
  `os.environ` with a safe default `GOOGLE_API_KEY` for unit tests, or
  refactor call sites to pass `env=` explicitly. **Size: S–M.**

- [x] **2.2 Add a real subprocess-path test for `DemucsVocalSeparator.separate()`**
  `tests/unit/test_vocal_separation.py` only exercises the
  `is_available()==False` passthrough and the cached-file shortcut — never
  the actual `run_tracked` subprocess call, which is exactly why 1.1 shipped
  unnoticed. **Fix:** add a test that mocks `SubprocessManager.run_tracked`
  (or the underlying `Popen`) to exercise the real call path and asserts on
  the arguments passed. **Size: S.**

- [x] **2.3 Add a cancellation-during-ffmpeg-stage test**
  No current test proves that cancelling a job mid-stage (`SOURCE_READY`,
  `MIXED`, `RENDERED`) actually stops the underlying ffmpeg process — it
  currently doesn't, for the untracked call sites (see 3.1). **Fix:** write
  this test now to document the current gap; it should start failing
  meaningfully once 3.1 is fixed, and passing after. **Size: S** (test now),
  depends on 3.1 for it to pass.

- [x] **2.4 Add an architectural-boundary test**
  Assert via import-graph/AST inspection that `app/cli.py` and
  `app/studio/server.py` never import `app.orchestration.runner` directly —
  this boundary is currently honored (verified by hand) but nothing enforces
  it going forward. **Size: S.**

- [x] **2.5 Wire a linter into CI**
  Add `ruff check --select F` (or `pyflakes`) as a CI step / pre-commit hook
  so classes of bugs like 1.2/1.3 are caught before merge going forward.
  **Size: S.**

---

## Phase 3 — Resilience & Consistency Gaps

- [x] **3.1 Route all ffmpeg/ffprobe subprocess calls through `SubprocessManager`**
  Only 2 of ~10 subprocess call sites (`app/media/timing.py`,
  `app/media/separation.py`) use the cancellation-aware, tracked
  `SubprocessManager.run_tracked`. Everything else — `app/ffmpeg.py`
  (`probe_media`, `mux_video_and_audio`, `stretch_audio_to_duration`),
  `app/media/extract.py`, `app/media/probe.py` — uses raw
  `subprocess.run(cmd, capture_output=True, text=True)` with **no timeout**
  and no registration with `SubprocessManager`. `render_final` (the final
  `RENDERED` stage of every studio job) goes through this untracked path.
  Practical effect: cancelling a job during these stages has no effect until
  the untracked subprocess finishes on its own, and a stuck ffmpeg process
  can block a thread-pool worker indefinitely.
  **Fix:** migrate these call sites to `SubprocessManager.run_tracked`, and
  add a configurable timeout as a safety net independent of cancellation.
  **Size: M.**

- [x] **3.2 Fix `StudioApplication` stage-listener leak**
  `app/orchestration/manifest.py`'s `_stage_listeners` is a process-global
  list; `StudioApplication.__init__` calls `add_stage_listener(...)` but
  `remove_stage_listener` (which exists) is never called anywhere in the app
  or test suite. Every `StudioApplication()` instantiation permanently leaks
  a listener — confirmed ~16 instantiations across 5 test files with no
  cleanup between tests, and an unbounded leak in a long-running server
  process proportional to job/app churn.
  **Fix:** add explicit cleanup (context manager or `close()`/`__del__` on
  `StudioApplication`) that calls `remove_stage_listener`. **Size: S–M.**

- [x] **3.3 Stop `app/config.py` from mutating global state at import time**
  `_load_dotenv()` runs unconditionally at module scope — `import
  app.config` has the side effect of writing into `os.environ` process-wide,
  making config hard to reset between tests and surprising for any
  transitive importer. **Fix:** make dotenv loading an explicit call inside
  `load_config()` rather than a module-import side effect. **Size: S.**
  (Pairs naturally with 2.1.)

- [x] **3.4 Declare `demucs` as an optional dependency**
  `app/media/separation.py` conditionally imports `demucs`, but
  `pyproject.toml` has no `[project.optional-dependencies]` entry for it. A
  fresh `pip install -e .` user gets silent `is_available() == False` with
  no guidance, despite `--vocal-removal demucs` being documented as a real
  CLI option. **Fix:** add a `demucs` extra to `pyproject.toml` and reference
  `pip install -e ".[demucs]"` from the README. **Size: S.**

- [x] **3.5 Add a dependency lockfile / version ceiling**
  Only `google-genai>=2.24.0` is pinned, no upper bound, no lockfile. A
  future breaking `google-genai` release could silently break every
  provider. **Fix:** add an upper bound and/or a lockfile
  (`uv.lock`/`requirements.txt` with hashes) for reproducible installs.
  **Size: S.**

- [x] **3.6 Standardize path-traversal checks on `Path.is_relative_to()`**
  `app/studio/server.py`'s static-file handler uses a string-prefix check
  (`str(target).startswith(str(STATIC_DIR))`) while
  `app/studio/application.py::resolve_media_artifact` correctly uses
  `Path.is_relative_to()`. Not currently exploitable given the fixed
  `/static/` prefix, but worth standardizing for defense-in-depth and
  consistency. **Size: S.**

- [x] **3.7 Sanitize `job_id` before building paths (defense-in-depth)**
  `job_dir_for(base, job_id)` does `Path(base) / "jobs" / job_id` with no
  validation. A `job_id` of literal `".."` resolves one directory level up
  from `base/jobs/`; bounded by the fact `job_id` is a single URL segment
  (can't contain `/`), so this is a minor info-disclosure edge case (probing
  for `base/manifest.json`), not a serious vuln — still worth an explicit
  `if ".." in job_id or "/" in job_id: reject` guard. **Size: S.**

---

## Phase 4 — Duplication Reduction

- [x] **4.1 Extract the shared provider retry/fallback loop**
  `app/translation/providers/gemini_flash.py`, `gemini_flash_lite.py`,
  `app/transcription/providers/gemini_transcribe.py`,
  `app/tts/providers/gemini_flash_tts.py`, and
  `app/tts/providers/gemini_live.py` each independently implement the same
  ~80-line model-fallback × key-rotation loop (diffed two of them directly:
  ~95% line-identical, differing only in schema constant and label strings).
  The retry logic itself is good (correctly distinguishes quota errors —
  rotate key, then mark model exhausted — from other errors — rotate model
  immediately) — it just needs to exist once.
  **Fix:** extract a shared helper, e.g. `_call_with_fallback(key_pool,
  model, fallback_models, exhausted_models, operation_label, fn)`,
  parameterized by the API call closure and label. Do this **after** Phase 1
  so the extraction starts from a codebase with the import bugs already
  fixed. **Size: M–L** (touches 5 files + their tests, but mechanical once
  the shared shape is designed).

---

## Phase 5 — Resolve Pipeline Duality (biggest change; do last)

- [x] **5.1 Decide the fate of `--mode fast` / the legacy pipeline**
  Two full, independently-tested pipelines coexist: "v1"
  (`app/pipeline.py`, `app/segment_pipeline.py`, `app/mixing.py`,
  `app/timing.py`, `app/manifest.py`, wired to `--mode fast`) and "v2"
  (`app/orchestration/*`, `app/media/*`, wired to the default `--mode
  studio`). They're not cleanly separated: `app/media/mixing.py` ("v2")
  imports `write_mono_s16_wav` from legacy `app.mixing` on every WAV write,
  and defines a dead `mix_ducked()` function (zero callers) explicitly
  commented "Legacy uniform-bed mix (kept for compatibility)" that reaches
  into `app.segment_pipeline`.
  **Decision executed: Option (a) — Retired `--mode fast` entirely.**
  - Deleted legacy pipeline files: `pipeline.py`, `segment_pipeline.py`,
    `mixing.py`, `timing.py`, `manifest.py`.
  - Deleted dedicated test files: `test_pipeline.py`, `test_segment_pipeline.py`,
    `test_mixing.py`, `test_timing.py`, `test_manifest_cache.py`.
  - Removed cross-imports in `app/media/mixing.py`, deleted dead `mix_ducked()`,
    inlined `WavWriter` in `write_wav()`.
  - Removed `--mode fast` branch and dead CLI wiring from `app/cli.py`.
  - Updated `README.md` and `AGENTS.md`.

- [x] **5.2 Clean up orphaned tooling and docs**
  - Deleted stale `verify_done.py` and removed references from `AGENTS.md`.
  - Moved ad-hoc scripts `scratch/test_picker.py` and `scratch/test_subprocess_picker.py`
    to `tests/manual/` with clear manual script docstrings. Removed `scratch/` directory.
  - Preserved historical reports in `docs/` and `spike-notes.md` pending explicit
    decision on consolidation or archiving.
  `verify_done.py` (referenced only in `AGENTS.md` prose, never run by
  CI/pytest) lists only the legacy v1 file set and is already stale relative
  to `app/orchestration/`, `app/media/`, `app/studio/`. `scratch/` (ad-hoc
  dev scripts, not pytest-discoverable tests) sits at repo root.
  `spike-notes.md` and the 11-step `docs/implementation-reports/` +
  `docs/validation-reports/` trees look like AI-assisted iteration
  artifacts rather than living docs.
  **Fix:** either delete/retire `verify_done.py` and update it to track the
  current tree if kept, move `scratch/` under `tests/manual/` or delete it,
  and consolidate the implementation/validation report trees into a single
  changelog or archive them out of the active source tree. **Size: S–M**
  **(judgment call on how aggressively to archive vs. delete).**

---

## Phase 6 — Performance Notes (no immediate action required)

These are lower-urgency observations, not confirmed bugs — revisit if job
sizes/segment counts grow:

- [x] **6.1 (optional) Kept as-is** `h_timed` in `runner.py` runs CPU-bound
  ratio-planning loops over all segments inline in an `async def` handler
  without `run_blocking(...)` wrapping (the WAV-duration I/O and
  `fit_segments_atempo` call are already correctly wrapped). Evaluated and
  intentionally kept synchronous: segment counts at current scale (tens to
  low hundreds) produce sub-millisecond execution times, so wrapping adds
  thread hop complexity for negligible gain. Revisit only if segment counts
  scale up to thousands.

---

## Phase 7 — UI/UX Improvements (Web Studio)

These can proceed in parallel with the backend phases above — no
dependency on Phase 1–6 work.

### 7.1 Critical: close the failure-to-recovery loop (highest priority)

- [x] **7.1.1** Make the red error banner (e.g. `[ALIGNMENT_QUALITY_ERROR]
  Low-confidence target alignment for: S0118 (0.36)`) clickable/scroll-linked
  directly to the named segment in the Transcript & Alignment Inspector,
  instead of leaving the user to scroll through all segments to find it.
- [x] **7.1.2** Auto-enable "Show Flagged Only" when a job has failed and the
  user is viewing the failure state, so the inspector list is pre-filtered
  to the relevant segment(s).
- [x] **7.1.3** Add an inline recovery action on the failing segment's card
  itself (e.g. "Accept anyway," "Regenerate alignment," "Edit timing")
  rather than relying solely on the global top-right "Resume" button, which
  gives no indication of whether resuming will simply fail again at the same
  segment.
- [x] **7.1.4** Add a short status caption under the job title clarifying
  state, e.g. *"Failed at stage 6 of 10 — fixable, resume available"* — so
  it's immediately clear this is a recoverable stall, not a dead job.

### 7.2 Stage tracker

- [x] **7.2.1 (judgment call)** Consider collapsing completed stages into a
  slim single-line breadcrumb once several are done, reserving the expanded
  card style (title + subtitle) for the current/failed and pending stages —
  reduces scroll distance to the part of the tracker that actually matters
  on a failed/in-progress job.

### 7.3 Timeline & waveform legend

- [x] **7.3.1** Verify that the 5 legend states (Fit / Atempo / Repair / Low
  Conf / Approved) are actually visually distinguishable at the rendered
  waveform block size — from the reviewed screenshot it's unclear whether
  Fit/Atempo/Repair render with enough contrast to be scannable at a glance.
  If not, increase color/contrast separation between fit-quality states,
  since spotting problem segments quickly is the point of this view.

### 7.4 Transcript & Alignment Inspector

- [x] **7.4.1 (judgment call)** Default high-confidence segments (e.g. above
  whatever threshold triggers flags) to a collapsed single-line view
  (source + target text only), expanding to the full editable card on click.
  Reserve always-expanded cards for flagged/low-confidence segments — reduces
  scroll burden across 100+ segment jobs.
- [x] **7.4.2** Add a visual severity cue (colored dot / left-border accent,
  matching the waveform legend colors) tied to each segment's confidence
  score, so problem segments can be scanned visually instead of reading each
  numeric badge individually.

### 7.5 Minor polish

- [x] **7.5.1 (judgment call)** Add a subtle visual separator or background
  tint between the LTR English-source column and the RTL Persian-target
  column in each segment card, to ease the eye-scan across the direction
  change.
- [x] **7.5.2** Normalize path display in "Verified Artifacts" chips (mixed
  `\`/`/` separators currently leak raw Windows paths like
  `tts\chunk-001\tts\chunk-001.wav`); consider hiding this section behind a
  "Debug info" disclosure for non-technical users.
- [x] **7.5.3 (judgment call)** Add an inline "Resume" affordance directly on
  resumable Job History cards (not just after opening the job), for
  intermediate-state jobs like `TRANSLATED` or `SOURCE_READY`.

---

## Summary — Suggested Execution Order

1. Phase 1 (bug fixes) — low risk, immediate value, do first.
2. Phase 2 (test hardening) — protects against regressions before further
   changes.
3. Phase 3 (resilience/consistency) — closes real gaps in cancellation,
   timeouts, and config hygiene.
4. Phase 4 (duplication) — do after Phase 1 so extraction starts from
   correct code.
5. Phase 5 (pipeline duality) — largest structural change, do once the above
   is stable; requires a product decision (5.1) before executing.
6. Phase 7 (UI/UX) — independent, can run in parallel with any of the above;
   prioritize 7.1 (failure-to-recovery loop) first within this phase, as
   it's the highest-leverage fix for the moment users are most likely to be
   frustrated.
7. Phase 6 (performance) — revisit only if usage patterns warrant it.