# Phase 3 Part A: YouTube / URL Ingestion Design and Findings

## 1. Investigation Findings (Evidence-Based)

### 1.1 Input flow today
- **CLI**: `app/cli.py` parses `--input/-i` and `--output/-o`. `main()` checks `args.input.exists()`, probes with `probe_media(args.input)`, enforces `media_info.duration_seconds <= config.max_duration_seconds`, and invokes `_run_studio_mode`. `_run_studio_mode` creates `StudioJobRequest(input_path=args.input, output_path=args.output, ...)` and executes `app.run_job_sync(req)`.
- **Studio Web Server**: `app/studio/server.py` handles:
  - `POST /api/upload`: streams raw file bytes into `<base_dir>/uploads/<sanitized_name>` via `unique_upload_path` and returns `{"path": ..., "filename": ..., "size": ...}`.
  - Native file picker: `app/studio/server.py:450` implemented `POST /api/pick-file`; the static UI intentionally does not call it (`studio.js` binds `#btn-pick-file` to the hidden file input). The route has been removed.
  - `POST /api/jobs`: reads JSON body requiring `input_path` or `source_url`, constructs `StudioJobRequest(...)`, and calls `self.studio_app.start_job(req)` returning HTTP 202 Accepted.
- **StudioApplication**: `start_job` calls `_build_context(req)`, checks that `input_path` exists, creates a `CancellationToken`, sets up `default_studio_context`, creates background task running `_run_job_wrapper`, and polls `get_status` up to 10s for the manifest to appear. `run_job_sync` is a synchronous runner wrapper using `asyncio.run(self.run_job_async(req))`.
- **Runner (`run_studio_job` in `app/orchestration/runner.py`)**: loads or creates the manifest via `v2manifest.create_job(Path(base_dir), job_id=job_id, input_path=ctx.input_path, ...)`. Validates `manifest.input_sha256 == sha256_file(ctx.input_path)` when resuming. First pipeline stage `h_source_ready` validates source via `validate_source(ctx.input_path)` and extracts audio.
- **File location**: Uploads live in `<base_dir>/uploads/<filename>`.

### 1.2 Media ownership rules
- `StudioApplication.delete_job()` in `app/studio/application.py` unlinks:
  1. `manifest.input_path`
  2. Files in `<base_dir>/uploads/` matching `stem == job_id`, `stem.startswith(f"{job_id}_")`, or `up_file.name == Path(input_path_str).name`.
  3. `manifest.output_path`
  4. Sibling dubbed files next to source: `src_p.parent / f"{src_p.stem}_dubbed{ext}"` for `.mp4`, `.mkv`, `.webm`, `.mov`, `.avi`.
  5. Any external files referenced in `manifest.artifacts`.
  6. The complete directory `job_dir` (`rmtree`).
- `_fork_media_paths(manifest, copy_id)` in `app/studio/application.py`:
  - Gives the duplicate its own source video at `<base_dir>/uploads/<copy_id><suffix>` via hard link (`os.link`), falling back to `shutil.copy2`.
  - Gives the duplicate its own distinct output path via `_unique_sibling(out, copy_id)`.
  - Because each job owns its own media paths keyed on its job id, deleting one job never unlinks another job's media.

### 1.3 Params and re-run machinery
- `JobManifest.params` (`app/orchestration/manifest.py`): holds a dictionary snapshot of requested re-runnable parameters.
- `manifest_params(manifest)` (`app/orchestration/rerun.py`): reads `manifest.params` or falls back to legacy fields (`source_language`, `target_language`, `output_path`).
- `RERUN_PARAM_STAGE` / `RERUNNABLE_PARAMS`: maps parameter names to the earliest pipeline stage they invalidate.
- `plan_rerun()`: enforces that all overrides belong to `RERUN_PARAM_STAGE` and raises `ConfigurationError` if no parameters changed and no explicit `from_stage` was provided ("nothing to re-run").
- **`source_url` placement**: `source_url` must be stored as an explicit attribute on `JobManifest` (`source_url: str | None = None`), NOT inside `manifest.params`.
  - *Justification*: `params` is exclusively for re-runnable settings that can trigger stage re-execution. Ingestion/source media is immutable for a job's lifetime; a re-run cannot change the source. Placing `source_url` in `params` would either fail `plan_rerun` validation as an unknown parameter or require adding it to `RERUN_PARAM_STAGE`, which is prohibited by STOP conditions.
  - Old manifests without `source_url` default to `None` in `JobManifest.from_dict()`.
  - Duplicates inherit `source_url=getattr(manifest, "source_url", None)` as informational metadata, but never re-download.

### 1.4 `SubprocessManager.run_tracked`
- Signature:
  ```python
  SubprocessManager.run_tracked(
      cmd: list[str],
      job_id: str | None = None,
      cancel_token: CancellationToken | None = None,
      timeout: float | None = None,
      **kwargs: Any,
  ) -> subprocess.CompletedProcess[Any]
  ```
- Default timeout: `DEFAULT_SUBPROCESS_TIMEOUT = 3600.0` seconds (1 hour), overridable via `DUB_SUBPROCESS_TIMEOUT` environment variable or explicit `timeout` argument.
- Cancellation and job_id: passed explicitly or resolved from contextvars (`current_job_id`, `current_cancel_token`). Cancellation is checked periodically (every <=0.25s). If cancelled, active processes for the job are terminated and `JobCancelledError` is raised.
- Process tree termination: on Windows, invokes `taskkill /F /T /PID <pid>`.
- `env` parameter: supported; `**kwargs` are forwarded to `subprocess.Popen`.
- Return/exceptions: returns `subprocess.CompletedProcess`. Raises `JobCancelledError` on cancellation, `subprocess.TimeoutExpired` on timeout, and `subprocess.CalledProcessError` if `check=True` and exit code is non-zero.

### 1.5 Studio HTTP server
- Dispatch: `SimpleHTTPRequestHandler` dispatching via `urllib.parse.urlparse(self.path).path` across `do_GET`, `do_POST`, `do_DELETE`, `do_OPTIONS`.
- Body parsing: `_read_json_body()` reads `Content-Length` bytes and parses JSON.
- Bind address: hardcoded `host="127.0.0.1"` with default `port=8765`. No `--host` CLI flag exists today.
- `Host` and `Origin` headers: currently, neither `Host` nor `Origin` is verified on `POST` or `DELETE` routes. Responses include `Access-Control-Allow-Origin: http://127.0.0.1:8765`.

### 1.6 ExitCode mapping
- Defined in `app/progress.py` (`ExitCode` enum) and handled in `app/cli.py` (`_exit_for_error`):
  - Bad input (e.g., invalid URL, missing `yt-dlp` binary, input not found, duration exceeded, `InputMediaError`): `ExitCode.INPUT_ERROR` (20).
  - Failed run (download failure during job run, tool crash, unexpected error): `ExitCode.INTERNAL_ERROR` (60).
  - CLI flag/syntax errors: `ExitCode.CLI_USAGE_ERROR` (2).
- yt-dlp exit codes: `download_media_url` only distinguishes `0` (success) from non-zero (`!= 0`, raises `MediaDownloadError` with scrubbed stderr). The application does not depend on specific non-zero exit codes (such as 100 or 101).

### 1.7 `probe_media`
- Signature: `probe_media(path: Path) -> MediaInfo` (`app/media/probe.py` and `app/ffmpeg.py`).
- Raises `InputMediaError` if the file does not exist.
- Raises `ProbeError` if ffprobe exits non-zero (non-media file or invalid format) or if ffprobe output JSON fails to parse.

### 1.8 `yt-dlp` binary and flags
- yt-dlp 2026.08.19 is on PATH in the current environment.
- Flags built by `build_ytdlp_command`:
  - `--ignore-config`: unverified (binary not installed)
  - `--no-playlist`: unverified (binary not installed)
  - `--merge-output-format mp4`: unverified (binary not installed)
  - `-f bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b`: unverified (binary not installed)
  - `--restrict-filenames`: unverified (binary not installed)
  - `--no-warnings`: unverified (binary not installed)
  - `-o`: unverified (binary not installed)
  - `--`: unverified (binary not installed)
  (Flags like `--retries 3`, `--socket-timeout 30`, `--newline`, and `--no-progress` are NOT in `build_ytdlp_command`).

### 1.9 ApiKeyPool lifetime in Studio (Report Only)
- In `app/studio/application.py`, `_build_context()` calls `default_studio_context(api_key=active_keys, ...)`.
- `active_keys` is a list of strings (`self.config.google_api_keys`).
- `ApiKeyPool.ensure(active_keys)` creates a **new** `ApiKeyPool` instance for every job.
- Therefore, in Studio `ApiKeyPool` is built **per job**, not once per process. A key evicted during job A does not stay evicted for subsequent jobs, and updating settings persists immediately for new jobs.

---

## 2. Ingestion Architecture Design

### 2.1 Download placement and lifecycle
- Multi-minute downloads must not block the HTTP handler thread.
- For `POST /api/jobs`:
  - When `source_url` is provided, `StudioJobRequest` accepts `source_url`.
  - The job directory and initial manifest are prepared immediately with `status = PipelineState.SOURCE_READY.value`, `source_url = normalized_url`, and `input_path` pointing to the designated target path `<base_dir>/uploads/<job_id>.mp4`.
  - `start_job` returns HTTP 202 Accepted within milliseconds.
  - The download executes as the first step of the background task (`_run_job_wrapper` or `app.download_source`), emitting SSE progress events (`download_started`, `download_completed`).
  - The download passes the job's `CancellationToken` to `SubprocessManager.run_tracked`, making it fully cancellable via `POST /api/jobs/<job_id>/cancel`.
  - If download fails or is cancelled:
    - Any temporary download directory is cleaned up.
    - Manifest is updated with `status = PipelineState.FAILED.value`, `failed_stage = PipelineState.SOURCE_READY.value`, and `error = scrub_text(...)`.
    - SSE emits `job_failed` with scrubbed error.
    - No corrupt or half-downloaded media is left on disk.

### 2.2 File storage and single-job ownership
- Ingested files live at `<base_dir>/uploads/<job_id>.mp4`.
- Because the filename stem strictly equals `job_id`:
  - `delete_job(job_id)` removes `<base_dir>/uploads/<job_id>.mp4` via existing rule `up_file.stem == job_id`.
  - No other job shares this filename.
  - Duplication (`_fork_media_paths`) creates a hard link or copy at `<base_dir>/uploads/<copy_id>.mp4`. Deleting the copy unlinks only `<copy_id>.mp4`, leaving the original untouched.
  - A new job submitted with the same URL gets its own distinct `job_id` and own file `<base_dir>/uploads/<new_job_id>.mp4`.

### 2.3 `source_url` in Manifest and Lifecycle Behavior
- Recorded as `manifest.source_url: str | None = None` (normalized URL with fragment stripped).
- **Resume**:
  - If `manifest.source_url` matches the requested URL, `manifest.input_path` exists on disk, and passes `probe_media`: skip download and resume from completed stages.
  - If `manifest.source_url` does not match requested URL: refuse with `ConfigurationError` (never silently overwrite).
  - If `manifest.input_path` is missing or probe fails: fail clearly with `InputMediaError("Source media missing; submit the job again")` (never auto-redownload).
- **Rerun**:
  - `plan_rerun` is completely untouched. `source_url` is not in `RERUNNABLE_PARAMS`. Rerun reuses cached stages without downloading. A rerun with no parameter changed is refused.
- **Duplicate**:
  - Never downloads. `_fork_media_paths` hard-links or copies source media. `copy_manifest.source_url` preserves original URL as metadata.

### 2.4 Error-to-Exit-Code Mapping
- URL validation error (CLI): `ExitCode.INPUT_ERROR` (20).
- Missing `yt-dlp` binary (CLI): `ExitCode.INPUT_ERROR` (20).
- Download failure / media probe failure: `ExitCode.INTERNAL_ERROR` (60).

### 2.5 Security and URL Scrubbing
- URLs in manifest errors, exceptions, and logs are scrubbed using `redact_url` / `scrub_text` to strip query tokens while preserving `v` query parameters for YouTube video IDs.
- SSRF protection in `validate_source_url`: rejects loopback, private IP ranges (RFC 1918), link-local, IPv6 loopback, leading dashes, credentials, non-http(s) schemes.
- Mutating routes origin protection: rejects requests with foreign `Host` or foreign `Origin`.

### 2.6 Existing Rules Touched
- HARD RULE: "Every copy owns its media paths" — fully upheld via `<job_id>.mp4` naming and `_fork_media_paths()`.
- HARD RULE: Delete-confirmation gate — untouched.
- Architecture boundaries: `app/cli.py` and `app/studio/server.py` reach downloader functionality exclusively through `StudioApplication`.
- `STAGE_ORDER` and `RERUN_PARAM_STAGE`: untouched (no STOP condition triggered).
