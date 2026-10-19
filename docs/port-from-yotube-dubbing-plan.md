# Plan: Porting Features & Capabilities from `yotube-dubbing` to `youtube-dub` (Revision 2)

## 1. Summary

`yotube-dubbing` is a secondary prototype project built with `uv` and `google-genai`. While `youtube-dub` (the primary project) is significantly more mature in its media dubbing pipeline—boasting sample-accurate PCM envelope ducking, parameter-aware multi-stage re-runs, job duplication with media isolation, an interactive waveform/timeline Web Studio, and quota planning—`yotube-dubbing` contains valuable robustness mechanisms, diagnostic tools, and developer tooling missing from `youtube-dub`. Specifically, it features direct YouTube URL ingestion via `yt-dlp`, permanent API key invalidation on authentication failure, transient exponential backoff with jitter (HTTP 500/502/503/504), subprocess credential redaction, structured job failure diagnostics, and lint/typing configurations (`.ruff.toml`, `mypy`).

This plan organizes the port into **5 focused, ordered phases**:
1. **Tooling Baseline**: Ruff and Mypy configurations and isolated repository formatting.
2. **Robustness Hardening**: Refined API key eviction, bounded transient retries, and explicit subprocess redaction.
3. **YouTube Ingestion**: System-binary `yt-dlp` integration strictly through `StudioApplication`.
4. **Diagnostics & Validation**: Offline job validation and structured failure responses through `StudioApplication`.
5. **TTS Bounded Concurrency (Optional & Opt-In)**: Thread-safe, indexed chunk concurrency gated by real baseline justification.

> [!IMPORTANT]
> **Working Tree State**: The working tree currently contains an unreviewed Phase 2 draft (`app/errors.py`, `app/keys.py`, `app/providers/retry.py`, `app/util/process_manager.py` modified, plus untracked tests). As detailed in the Clean Tree Precondition, this draft must be moved into a dedicated branch before Phase 1 begins, ensuring Phase 1 starts on a completely clean tree.

---

## 2. Gap Table

| Feature or Idea | Where it lives in `yotube-dubbing` | Present in `youtube-dub`? | Value | Port Effort | Risks / Conflicts with `youtube-dub`'s `AGENTS.md` |
|---|---|---|:---:|:---:|---|
| **Modern Tooling: Ruff & Mypy Configuration** | `.ruff.toml`, `pyproject.toml:23-31` | **No**. `.ruff.toml` does not exist in `youtube-dub` (verified via `git ls-files`). `AGENTS.md:398` notes: *"No explicit linter/formatter config file exists"*. `mypy` is not installed or configured in dev extras. | **High** | **S** | Formatting must be committed in an isolated styling commit recorded in `.git-blame-ignore-revs` so blame history remains clean. |
| **API Key Authentication Invalidation** | `src/youtube_dub/providers/keys.py:30-46` (`ApiKeyPool.invalidate_key`), `src/youtube_dub/providers/gemini/executor.py:107-113` | **Deficient in baseline `HEAD`**. `app/keys.py:11-102` historically had `next_key` and `set_current_key`, but no mechanism to evict permanently invalid keys; bad keys continued cycling in rotation. | **High** | **S** | Must distinguish key invalidity (`API_KEY_INVALID` / HTTP 401) from HTTP 403 `PERMISSION_DENIED` (model tier or regional limits, not a bad key) to prevent accidental pool wipeout. |
| **Transient Error Exponential Backoff & Jitter** | `src/youtube_dub/providers/gemini/executor.py:91-105` (retries 500, 502, 503, 504 with `min(max_delay, initial_delay * 2^(attempt-1)) + jitter`) | **Deficient in baseline `HEAD`**. `git show HEAD:app/providers/retry.py:129-161` confirms non-429 errors (500, 503, drops) immediately broke the key loop and fell through to candidate model + 1 without retry or backoff. | **High** | **S** | Needs a hard cap of 5 transient retries total per call and at most 2 per model/key pair. Must update 5 existing unit tests that assert immediate fallback on 503. |
| **Subprocess API Key & Secret Redaction** | `src/youtube_dub/media/process_runner.py:26-38` (`_redact_cmd` strips `--api-key`, `-k`, `key=...`) | **Missing in baseline `HEAD`**. `app/util/process_manager.py:106,140,241` logged raw command lists without sanitizing secrets. | **Med** | **S** | `youtube-dub` does not pass API keys to subprocesses today; primary value is protecting future `yt-dlp` arguments (`--cookies`, `--username`, `--password`, `--header`). Redaction must use an explicit allowlist and cover `CompletedProcess.args`. |
| **Direct YouTube URL Ingestion (`yt-dlp`)** | `src/youtube_dub/studio/application.py:163-190` (`download_youtube_media`), `src/youtube_dub/cli.py:21,44-46` (`--url`), `src/youtube_dub/studio/server.py:78,88` (`source_url`) | **No**. `app/cli.py:51-58` only accepts local `--input` files; Web Studio requires local uploads. | **High** | **M** | Must invoke `yt-dlp` strictly as a PATH binary via `StudioApplication`. Download must be idempotent, own its media path, validate URLs, and never share files that `delete_job()` could delete. |
| **Job Manifest & Artifact Integrity Validator** | `src/youtube_dub/cli.py:93-98` (`validate`), `src/youtube_dub/studio/application.py:192-208` (`validate_job`) | **No**. `youtube-dub` has `GET /api/inspect` (media probe only), but no command to audit an existing job's manifest consistency against on-disk stage artifacts. | **Med** | **S** | Read-only diagnostic tool. Must route through `StudioApplication.validate_job` to respect architecture boundary. |
| **Structured Job Failure Response & Suggested Actions** | `src/youtube_dub/studio/schemas.py:6-23` (`JobFailureDetails`, `SuggestedAction`), `src/youtube_dub/studio/server.py:46-63` | **Partial**. `app/orchestration/manifest.py:100-104` and `app/studio/server.py` return raw strings for `error` and `failed_stage`. No actionable buttons or error codes. | **Med** | **S** | Enhances Web Studio UI by recommending specific remediation actions (e.g. "Retry Stage", "Switch Voice"). |
| **Bounded Concurrency for TTS Chunk Synthesis** | `src/youtube_dub/pipeline/stages/synthesize.py:52-68` (`asyncio.Semaphore(max_concurrent_tts_calls)`), `config/loader.py:24` | **No**. `app/tts/service.py:188-218` synthesizes chunks sequentially one by one in a synchronous loop. | **Med** | **L** | **Optional & Opt-In**. Race hazard on shared `ApiKeyPool` active key pointer; unlocked counters in `TTSService`; risk of out-of-order chunk assembly. Default must remain 1. |

---

## 3. Not Worth Porting

The following items from `yotube-dubbing` were evaluated and rejected:

1. **FastAPI & Uvicorn HTTP Server** (`src/youtube_dub/studio/server.py`): `youtube-dub` deliberately uses Python's standard library `ThreadingHTTPServer` to maintain a zero-runtime-dependency HTTP layer for a local CLI/studio tool, and already implements SSE streaming, HTTP Range media streaming, and security headers natively. Adding FastAPI/Uvicorn/Starlette introduces unnecessary external dependencies.
2. **Linear / Naive Pipeline Runner & Stages** (`src/youtube_dub/pipeline/runner.py`): `yotube-dubbing` only supports linear waterfall execution and has placeholder alignment (`docs/final-polish-audit.md:19`). `youtube-dub` has a vastly superior DAG stage invalidation engine, parameter-to-stage re-runs, and repair loops.
3. **FFmpeg `amix` Audio Mixing** (`src/youtube_dub/media/mixing.py`): `yotube-dubbing` runs a crude `ffmpeg` `amix` filter at fixed volume. `youtube-dub`'s `app/media/mixing.py` implements sample-accurate envelope ducking, attack/release ramps, voice onset alignment, and peak limiting.
4. **PassThrough Vocal Separation Hardcoding** (`src/youtube_dub/pipeline/stages/mix.py:54`): `yotube-dubbing` hardcodes passthrough vocal separation. `youtube-dub` already has a dynamic `VocalSeparator` protocol, cached stem detection, and Demucs integration in `app/media/separation.py`.
5. **Pydantic Domain Models** (`src/youtube_dub/domain/models.py`): `youtube-dub` uses standard Python `dataclasses` with immutability (`frozen=True`) and explicit serialization; adding Pydantic runtime models to the domain layer adds overhead without benefit.
6. **Polled Studio Web Frontend** (`src/youtube_dub/studio/static/app.js`): `yotube-dubbing` uses an MVP HTML table polling every 3 seconds. `youtube-dub` already has a professional Web Studio with SSE live events, waveform rendering, segment inspector, and timeline navigation.
7. **Ungated Job Clean / Delete CLI** (`src/youtube_dub/cli.py:100-106`): Directly deletes job directories without confirmation, violating `youtube-dub`'s core rule: *"HARD RULE: deleting a job requires confirmation at the endpoint"*.

---

## 4. Verification of Architectural Claims & Evidence

### 4.1. Pre-Change `RetryLoop` Behavior on Non-429 Errors
- **Command & Finding**: `git show HEAD:app/providers/retry.py` lines 129-161 shows that `_handle_error` only handled `is_429_or_quota_error(exc)`. For all other exceptions, it logged a warning and returned `False`.
- **Impact**: In `run()` / `run_async()`, returning `False` broke the key loop immediately. Consequently, transient server errors (HTTP 500, 502, 503, 504, or network drops) immediately abandoned the current model on the first key, skipped all remaining keys for that model, and fell through to candidate model + 1 without retry or backoff. If fallback models were not configured, the entire operation failed immediately.

### 4.2. Existing Tests Depending on Immediate Fallback on 503
An audit of `tests/` identified exactly **5 unit tests** that assert a model failing with `503 UNAVAILABLE` is called exactly once before immediately switching to the next candidate model:
1. `tests/unit/test_provider_retry.py::test_execute_with_retry_immediate_model_fallback_on_non_429`: Asserts `calls == [("model-a", "key-1"), ("model-b", "key-1")]`.
2. `tests/unit/test_model_fallbacks.py::test_translation_fallback_on_model_error`: Asserts `call_models == ["gemini-3.8-flash", "gemini-3.5-flash"]`.
3. `tests/unit/test_model_fallbacks.py::test_repair_fallback_on_model_error`: Asserts `call_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]`.
4. `tests/unit/test_model_fallbacks.py::test_transcribe_fallback_on_model_error`: Asserts `call_models == ["gemini-3.5-transcribe", "gemini-2.5-flash"]`.
5. `tests/unit/test_model_fallbacks.py::test_tts_flash_fallback_on_model_error`: Asserts `call_models == ["gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]`.

*Decision*: In Phase 2, when transient retries are enabled by default, these 5 tests must be consciously updated to expect up to 2 retries (3 calls on the primary model) before model fallback, or explicitly inject a zero-retry configuration.

### 4.3. Architecture Boundary Pinning
- **Location**: `tests/unit/test_architecture_boundaries.py`.
- **Constraint**: The AST check `check_no_runner_import(file_path)` explicitly asserts that neither `app/cli.py` nor `app/studio/server.py` imports `app.orchestration.runner` directly:
  > *"It must only reach orchestration through app.studio.application.StudioApplication."*
- **Design Impact**: CLI options (`--url`, `--validate`) and Studio endpoints (`source_url`) must **never** instantiate orchestrators or downloaders directly. All operations must be exposed as methods on `StudioApplication` in `app/studio/application.py`.

### 4.4. TTS Execution Model & Concurrency Primitive
- **Inspection of `app/tts/service.py` & `app/tts/providers/gemini_flash_tts.py`**:
  `TTSService.synthesize_project` is an `async def` calling `await provider.synthesize_chunk(...)`.
  In `gemini_flash_tts.py:146-152`, `synthesize_chunk` delegates to `await asyncio.to_thread(self._call, ...)`.
  `self._call` is **synchronous blocking code** calling `genai.Client.models.generate_content(...)`.
- **Concurrency Primitive**: Because the underlying provider uses worker threads via `asyncio.to_thread`, concurrency in Phase 5 must be bounded via `asyncio.Semaphore` at the `asyncio` task scheduling layer in `TTSService.synthesize_project`.
- **Concurrency Hazards Identified**:
  1. *Key Pointer Mutation*: `ApiKeyPool.set_current_key` is synchronized with a thread lock, but concurrent workers could overwrite each other's active key pointer. Workers must hold a stable key lease snapshot for an attempt.
  2. *Unlocked Counters*: Lines 203-206 in `app/tts/service.py` increment `self.primary_requests += 1` and `self.overflow_requests += 1` without synchronization.
  3. *Chunk Order Scrambling*: `paths.append(out)` appends in completion order. Concurrently completed chunks would scramble audio order. Paths must be assigned to pre-allocated indices: `paths[idx] = out`.

### 4.5. Tooling State & Quantified Lint/Type Metrics
1. **Existing Config**: `.ruff.toml` does **not** exist in `youtube-dub` (verified via `git ls-files .ruff.toml`). `mypy` is not installed in `.venv` and not listed in `pyproject.toml` dev extras.
2. **Ruff Metrics (Proposed: `E, F, W, I, B, UP` @ 120)**:
   - **Formatter Impact**: `101 files would be reformatted, 67 files already formatted` (out of 168 files).
   - **Linter Violations**: **167 total violations** after formatting (was 382 unformatted; 314 auto-fixable, 68 non-auto-fixable).
     - Breakdown: `W`: 140 (136 `W293` blank line whitespace), `I`: 72 (`I001` unsorted imports), `E`: 59 (51 `E501` line > 120, 8 `E402`), `F`: 57 (44 `F401` unused imports, 6 `F841`, 4 `F541`), `UP`: 37 (`UP035`, `UP037`, `UP041`), `B`: 17 (`B905` zip without strict, `B904`).
     - **Draft Changes In Working Tree**: 12 of the 382 violations reside inside the unreviewed Phase 1 changes (e.g. `UP035`, `F821` missing `Sequence` import in `process_manager.py`).
3. **Mypy Metrics**: Running `mypy app/ --ignore-missing-imports` produced **37 errors** across `app/`. Exactly 4 of these errors are in the unreviewed draft changes; baseline `HEAD` has only **33 errors** across 5 files. A baseline configuration will allow `mypy` to pass immediately.

---

## 5. Phased Port Plan

### Precondition: Clean Working Tree Setup
Before Phase 1 begins, the unreviewed Phase 2 draft changes currently in the working tree must be preserved into a dedicated branch to establish a clean working tree on `master`:
```powershell
git checkout -b draft/phase2-robustness
git add app/ tests/unit/test_keys_invalidation.py tests/unit/test_retry_transient_backoff.py tests/unit/test_process_manager_redaction.py
git commit -m "wip: draft phase 2 changes saved before tooling baseline"
git checkout master
```

---

### Phase 1: Tooling Baseline (Ruff & Mypy) [DONE]
*Scope*: Establish linting, formatting, and static typing standards on a clean tree so all subsequent ported code is verified under automated rules.

- **Files to Modify / Create**:
  - `.ruff.toml` (new):
    ```toml
    line-length = 120
    target-version = "py311"

    [lint]
    select = ["E", "F", "W", "I", "B", "UP"]
    ignore = ["E501", "B008"]  # Allow long prompt templates; bugbear function calls in defaults
    ```
  - `pyproject.toml`:
    - Add `"mypy>=1.10.0"` to `[project.optional-dependencies] dev`.
    - Add `[tool.mypy]` baseline configuration:
      ```toml
      [tool.mypy]
      python_version = "3.11"
      ignore_missing_imports = true
      follow_imports = "silent"
      warn_unused_ignores = true
      ```
  - `.git-blame-ignore-revs` (new): Record the SHA of the dedicated formatting commit.
- **Ordered Execution & Commits**:
  1. *Commit 1 (Config & Dev Dependencies)*: Add `.ruff.toml`, update `pyproject.toml`, and install dev dependencies via `pip install -e ".[dev]"`.
  2. *Commit 2 (Dedicated Formatting Commit)*: Run `ruff format .` (reformatting 101 files, zero logic changes). Verify all 658 baseline tests pass. Add this commit SHA to `.git-blame-ignore-revs`.
  3. *Commit 3 (Safe Auto-Fixes)*: Run `ruff check --select I,W,UP --fix .` (resolving unsorted imports, blank line whitespace, and pyupgrade idioms).
  4. *Commit 4 (Mypy Baseline)*: Add `[tool.mypy]` baseline section ensuring `python -m mypy app/` passes cleanly.
- **Tests & Verification**:
  - `python -m ruff check .`
  - `python -m ruff format --check .`
  - `python -m mypy app/`
  - `python -m pytest -m "not integration"` (all 658 tests green).
- **AGENTS.md Updates**:
  - Replace line 398 (*"No explicit linter/formatter config file exists"*) with `.ruff.toml` and `pyproject.toml` guidelines.
  - Document pre-commit checks: `ruff check .`, `ruff format --check .`, `mypy app/`, and `pytest -m "not integration"`.
  - Document `git config blame.ignoreRevsFile .git-blame-ignore-revs`.
- **Acceptance Criteria**:
  - Working tree on `master` is clean and formatted.
  - Full test suite passes without errors.

---

### Phase 2: Robustness Hardening (Key Eviction, Transient Backoff, Redaction)
*Scope*: Bring back the draft changes, apply critical fixes (structured error classification, bounded retry budget, explicit subprocess allowlist), and update affected unit tests.

- **Rebase & Restoration**:
  Cherry-pick or rebase `draft/phase2-robustness` onto the newly formatted `master`:
  `git cherry-pick draft/phase2-robustness`
- **Design Corrections Applied**:
  1. *Structured Error Classification (`app/errors.py`)*:
     - Eliminate bare-number substring matching (`"401"`, `"403"`, `"500"`, `"503"`).
     - Match structured status codes (`getattr(exc, "code", None)` in `(401, 500, 502, 503, 504)`).
     - Match exact status tokens: `UNAUTHENTICATED`, `API_KEY_INVALID`, `UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`, and specific phrases like `"api key not valid"`.
     - HTTP 403 `PERMISSION_DENIED`: Do **not** evict by default (treated as model fallback). Evict **only** if the message explicitly indicates the key is invalid, revoked, disabled, or expired.
     - HTTP 429 (`RESOURCE_EXHAUSTED`): Strictly isolated from transient and auth errors.
  2. *Bounded Transient Retries (`app/providers/retry.py`)*:
     - Semantics: Defined strictly as **RETRIES** (additional attempts after initial failure).
     - Limits: At most **2 transient retries per (model, key) pair**, and a hard cap of **5 transient retries total per `RetryLoop` call**.
     - Model Fallback: After retries on a model are exhausted, advance to the next candidate model rather than failing immediately.
     - Defaults: Initial delay 1.0s, max delay 30.0s, jitter up to 50%, injectable `sleep_fn`.
  3. *Explicit Subprocess Allowlist (`app/util/process_manager.py`)*:
     - Replace generic heuristic and bare `-p` with an explicit allowlist in both `--flag value` and `--flag=value` forms:
       `--api-key`, `--token`, `--password`, `--username`, `--video-password`, `--cookies`, `--cookies-from-browser`, `--header`, `--add-header`, `--proxy`, `--ap-password`, `--ap-username`.
     - Update `CompletedProcess(redacted_cmd, ...)` so `result.args` cannot leak raw secrets.
     - Sanitize debug logging of process stdout/stderr to truncate or mask query parameters containing auth signatures.
  4. *Update the 5 Affected Tests*:
     - Update `test_provider_retry.py` and the 4 provider fallback tests in `test_model_fallbacks.py` to account for transient retries on 503.
- **Files to Modify**:
  - `app/errors.py`: Structured `is_auth_error` and `is_transient_error`.
  - `app/keys.py`: `ApiKeyPool.invalidate_key`, `has_keys`, explicit empty-pool errors.
  - `app/providers/retry.py`: Refined retry loop with 5-retry global cap, 2-retry model limit, and injectable sleep.
  - `app/util/process_manager.py`: Explicit allowlist redaction in logs, `CompletedProcess.args`, and exceptions.
- **Tests to Add / Update**:
  - `tests/unit/test_keys_invalidation.py`: Eviction, wraparound, empty pool behavior, thread-safety.
  - `tests/unit/test_retry_transient_backoff.py`: 5-retry global budget cap, 2-retry model cap, injectable sleep, false-positive protection (numbers like "401" in text ignored), 403 non-eviction.
  - `tests/unit/test_process_manager_redaction.py`: Masking allowlist flags, `CompletedProcess.args` safety, and verification that existing FFmpeg/Demucs commands remain unaltered.
  - Update the 5 existing tests in `test_provider_retry.py` and `test_model_fallbacks.py`.
- **AGENTS.md Updates**:
  - Document key eviction policies and transient retry budget in Architecture Guidelines.
- **Acceptance Criteria**:
  - Transient 503 errors retry up to 2 times on primary model, then fall back to secondary model, terminating at the 5-retry global ceiling.
  - All unit tests pass without network access or real Gemini calls.

---

### Phase 3: YouTube Ingestion via `yt-dlp`
*Scope*: Integrate direct YouTube URL downloading strictly through `StudioApplication` using an external `yt-dlp` binary on PATH.

- **System Binary Policy (Decision 1)**:
  `yt-dlp` is strictly an external binary found on `PATH` (`shutil.which("yt-dlp")`). No `youtube-dl` fallback, and no Python-package hybrid. Missing `yt-dlp` raises a clear error with exit code `ExitCode.INPUT_ERROR`.
- **Architecture Boundary & Media Isolation**:
  - All CLI and Studio requests invoke `StudioApplication.download_source(job_id, url)`. Neither `cli.py` nor `server.py` imports subprocesses or lower-level downloaders directly.
  - Destination Path: `<job_dir>/source/input.mp4`. Never stored in shared directories where `delete_job()` on one job could delete media for another.
  - URL Validation: Validate server-side that scheme is `http` or `https`. Pass the URL after `--` to prevent argument injection:
    `[yt_dlp, "--format", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best", "--merge-output-format", "mp4", "--no-playlist", "-o", str(target_path), "--", url]`
  - Timeout: Configured via `SubprocessManager.run_tracked(timeout=...)`.
  - Idempotency: Skip re-download **only** if the target file exists, passes `probe_media`, **and** `manifest.params["source_url"]` matches the requested URL. Otherwise re-download.
  - Rerun / Duplicate Safety: `--rerun` and `--duplicate` never re-download and enforce the HARD RULE that every copy owns its media paths (via copy or hard link).
- **Files to Modify / Create**:
  - `app/media/download.py` (new): Low-level download execution via `SubprocessManager.run_tracked`.
  - `app/studio/application.py`: Add `StudioApplication.download_source(job_id: str, url: str) -> Path` and URL job initialization.
  - `app/cli.py`: Add `--url` option. Invokes `StudioApplication`.
  - `app/studio/server.py`: Handle `source_url` in `POST /api/jobs` via `StudioApplication`.
  - `app/studio/static/index.html` & `app/studio/static/studio.js`: Add YouTube URL input with progress indicator.
- **Tests to Add**:
  - `tests/unit/test_youtube_download.py`: Mock process runner testing exact yt-dlp arguments, `--` separator, missing binary error, URL validation, and cancellation.
  - `tests/unit/test_cli_url_ingest.py`: Test `--url` handling via `StudioApplication`.
  - `tests/unit/test_architecture_boundaries.py`: Verify boundary test passes with new CLI/Studio additions.
- **AGENTS.md Updates**:
  - Document `--url` CLI argument and `yt-dlp` PATH binary prerequisite.
- **Acceptance Criteria**:
  - CLI and Web Studio accept YouTube URLs, download media into isolated job directories, and proceed with dubbing.
  - Architecture boundary AST test passes cleanly.

---

### Phase 4: Diagnostics & Validation
*Scope*: Offline job integrity validation and structured Web Studio failure details through `StudioApplication`.

- **Architecture Boundary Compliance**:
  - `cli.py --validate <job-id>` and `GET /api/jobs/<id>` call `StudioApplication.validate_job(job_id)`.
  - Implementation in `app/orchestration/validator.py` checks manifest consistency, stage statuses, and on-disk artifact existence.
  - Web Studio failure responses include structured action hints (`retry_stage`, `switch_voice`, `check_credentials`).
- **Files to Modify / Create**:
  - `app/orchestration/validator.py` (new): Validation engine.
  - `app/studio/application.py`: Add `validate_job(job_id: str) -> list[str]`.
  - `app/cli.py`: Add `--validate <job-id>` flag.
  - `app/studio/server.py`: Structured `JobFailureDetails` response on job errors.
- **Tests to Add**:
  - `tests/unit/test_job_validator.py`: Test healthy job validation, missing artifact detection, and corrupt manifest handling.
- **AGENTS.md Updates**:
  - Document `--validate` CLI command.
- **Acceptance Criteria**:
  - `--validate` reports job health offline with zero network calls.

---

### Phase 5: TTS Bounded Concurrency (Optional & Opt-In) [SKIPPED FOR NOW]
*Scope*: Introduce thread-safe, indexed chunk concurrency for TTS synthesis, strictly opt-in and gated by real baseline verification. (Skipped for now).

- **Explicit Decision Point & Baseline Requirement**:
  - A mock-latency fixture cannot measure real Gemini rate-limit (429) behavior.
  - Before writing concurrency implementation, conduct a short baseline measurement on real Gemini endpoints on a synthetic fixture to measure wall time and 429 frequency.
  - **Decision Point**: User must explicitly approve quota spend for this baseline run. If declined or if TTS is not the pipeline bottleneck, **Phase 5 is skipped**.
- **Architecture & Hazard Mitigation**:
  - Default: `max_concurrent_tts_calls = 1` (proven sequential behavior). Opt-in via `DUB_MAX_CONCURRENT_TTS_CALLS`.
  - Primitive: `asyncio.Semaphore` managing `asyncio.to_thread` worker threads.
  - Deterministic Ordering: Pre-allocated output list `paths: list[Path] = [None] * len(chunks)` indexed by chunk position (`paths[idx] = out`) to guarantee audio assembly order.
  - Key Leasing: Provide thread-safe key leasing in `ApiKeyPool` so worker threads snapshot an active key lease for an attempt rather than mutating a shared global pointer mid-flight.
  - Synchronized Metrics: Protect `self.primary_requests` and `self.overflow_requests` in `TTSService` with a lock.
- **Files to Modify**:
  - `app/config.py`: Add `max_concurrent_tts_calls: int = 1`.
  - `app/tts/service.py`: Semaphore-bounded chunk dispatch, indexed path assignment, locked metrics.
  - `app/keys.py`: Thread-safe key leasing snapshot.
- **Tests to Add**:
  - `tests/unit/test_tts_concurrency.py`: Semaphore enforcement, deterministic path ordering, cache sidecar safety.
  - `tests/unit/test_keys_concurrency.py`: Concurrent key leasing under simulated rotation.
- **AGENTS.md Updates**:
  - Document `DUB_MAX_CONCURRENT_TTS_CALLS` setting.
- **Acceptance Criteria**:
  - Concurrent synthesis produces identical, deterministic chunk ordering to sequential runs with zero race hazards.

---

## 6. Pre-Deletion Checklist for `yotube-dubbing`

Before `yotube-dubbing/` is deleted from the workspace, the following checklist must be satisfied with verified evidence:

- [ ] **Phases 1-4 merged and verified in `youtube-dub`** (and Phase 5 if approved).
- [ ] **Archive Creation**:
  - [ ] Create a full git bundle of `yotube-dubbing`:
    ```powershell
    git -C c:\Users\fazeli\source\github\yotube-dubbing bundle create c:\Users\fazeli\source\github\yotube-dubbing-backup.bundle --all
    ```
    Retain this bundle for a 30-day safety period after directory deletion.
- [ ] **Tests and fixtures migrated**:
  - [ ] Useful test cases from `yotube-dubbing/tests/` migrated into `youtube-dub/tests/unit/`.
  - [ ] Full `youtube-dub` test suite passes (676+ tests).
- [ ] **Documentation and scripts reviewed**:
  - [ ] Operational troubleshooting notes from `yotube-dubbing/docs/operations.md` reviewed and merged where relevant.
- [ ] **Verified Git Status (Read-Only Checks Completed)**:
  - [x] Working tree clean on `main` (`git status` shows clean, HEAD at `c07deb4`).
  - [x] Unpushed commits: 0 (`Your branch is up to date with 'origin/main'`).
  - [x] Remote verified: `origin https://github.com/vibeversa/yotube-dubbing.git`.
  - [x] Git stash list: Empty.
  - [x] Remote branches: All 3 feature branches (`origin/docs/audit-t01-...`, `origin/fix/t11-...`, `origin/fix/t12-...`) are 100% merged into `main` (`git branch -r --merged main`).
  - [x] Ignored files: Checked `git status --ignored`; only `.venv/` and `__pycache__` exist on disk. No untracked assets or data.
  - [x] Secrets check: Confirmed no `.env` file exists in `yotube-dubbing/`.
  - [x] Sample data: Confirmed `data/jobs/8a6a9cc2-...` contains only dummy placeholder metadata.
- [ ] **Final User Review & Authorization**:
  - [ ] User gives final confirmation to remove `yotube-dubbing/`.

---

## 7. Open Questions

1. **Phase 1 Formatting Commit Coordination**: Are you ready for Phase 1 to proceed by saving the current working tree draft to `draft/phase2-robustness`, running the formatting pass, and recording the revision in `.git-blame-ignore-revs`?
2. **Phase 5 Real Baseline Run**: When Phase 5 is reached, do you want to approve a single short run on a synthetic fixture to measure real Gemini 429 behavior, or should Phase 5 be omitted to keep TTS strictly sequential?
