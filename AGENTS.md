# AGENTS.md

## Project overview

`youtube-dub` is a Python CLI tool that dubs MP4 videos by translating audio to Persian using Gemini Live Translation. The entry point is `dub.py` (which imports `app.cli.main`). Source lives in `app/`, tests in `tests/`. The project is a single package (not a monorepo).

## Setup / dev environment

- Requires Python 3.11+, FFmpeg, and yt-dlp installed and available in PATH (yt-dlp is required for --url and URL ingestion).
- Install the package in editable mode: `pip install -e .`
- Install dev dependencies: `pip install -e ".[dev]"` (this adds pytest and pytest-asyncio).
- Copy `.env.example` to `.env` and set `GOOGLE_API_KEY`. Other env vars have defaults.
- The virtual environment is `.venv` — activate it before running anything: `.\.venv\Scripts\Activate.ps1` on Windows.

## Usage

Run the CLI with `python -m app.cli` or directly `python dub.py`.

### Basic command

```bash
python -m app.cli --input video.mp4 --output dubbed.mp4
```

This performs a standard studio dubbing pipeline: speech-to-text → translation → TTS → alignment → mixing → muxing.

### All available flags

#### Required arguments

- **`--input` / `-i`** – Path to the input MP4 video file (mutually exclusive with `--url`; required unless `--rerun` or `--duplicate` is used).
- **`--url`** – URL of source video to download via `yt-dlp` and dub (mutually exclusive with `--input`; requires `yt-dlp` on PATH; required unless `--rerun` or `--duplicate` is used).
  - Accepted URLs: only `http` and `https` schemes with a valid host.
  - Rejected URLs: `file:`, `ftp:`, `javascript:`, missing host, whitespace/control chars, leading dash, embedded credentials (`user:pass@`), `localhost`, and loopback/private/link-local/unspecified IP literals (`127.x`, `10.x`, `192.168.x`, `169.254.x`, `::1`, `0.0.0.0`); length capped at 2048. Fragments are stripped.
  - Downloads never repeat on `--resume`, `--rerun`, or `--duplicate`.
- **`--output` / `-o`** – Path to the output dubbed MP4 file (required for both `--input` and `--url`, unless `--rerun` or `--duplicate` is used).

#### Job management

- **`--job-dir`** – Durable job directory for manifest and cached artifacts (default: `<output>.job`).
- **`--resume`** – Resume an existing job from its last completed stage, reusing cached artifacts.
- **`--force-stage`** – Re-run from a specific stage (e.g., `TRANSLATED`, `TTS_PARTIAL`, `MIXED`); drops earlier stages from the cache.
- **`--rerun <job-id>`** – Re-run an **existing** job with new parameters, reusing the stages those parameters do not affect. See [Re-running a job with new parameters](#re-running-a-job-with-new-parameters).
- **`--duplicate <job-id>`** – Copy an **existing** job into a new one and re-run the copy, leaving the original completely untouched. See [Duplicating a job](#duplicating-a-job).
- **`--from-stage`** – With `--rerun`/`--duplicate`, re-run from at least this stage. Never honoured if it is later than the stage the changed parameters already require.
- **`--as <name>`** – With `--duplicate`, name the new job (default: `<job-id>-copy`, then `-copy-2`, …). Sanitised like a Studio job title.

#### Language & content context

- **`--source-lang` / `--source-language`** – Override source language (default: `en` / detected).
- **`--target-lang` / `--target-language`** – Override target language (default: `fa` / from config).
- **`--context`** – Video content genre: `auto` (detect from transcript), `course`, `comedy`, `tech`, `documentary`, `story`, `vlog`.

#### Voice & TTS options

- **`--voice`** – TTS voice profile ID (default: `fa-narrator-01`). Options: `fa-narrator-01`, `narrator`, `fa-male-01`, `fa-female-01`, `male`, `female`, `puck`, `charon`, `fenrir`, `kore`, `aoede`. A named voice is used exactly as selected; only the narrator default is resolved from `--gender`.
- **`--gender`** – Speaker gender: `auto` (detect from source audio), `male`, `female`.
- **`--tts-strategy`** – TTS quota routing: `quality` (best quality), `balanced` (default), `throughput` (speed).

#### Audio processing & mixing

- **`--bed-db`** – Background bed attenuation in dB under dubbed speech (studio mode, default: `-28.0`).
- **`--dialogue-db`** – Dubbed dialogue volume boost in dB (studio mode, default: `4.0`).
- **`--vocal-removal`** – Vocal isolation strategy: `auto` (use Demucs if installed), `demucs` (isolate vocals), `none` (keep original audio).
- **`--mute-speech`** – Mute original audio under speech windows completely instead of ducking.

#### Model overrides

- **`--translation-model`** – Override primary translation model (default: `gemini-3.8-flash`).
- **`--transcribe-model`** – Override primary transcription model (default: `gemini-3.5-transcribe`).
- **`--tts-model`** – Override primary TTS model (default: `gemini-3.1-flash-tts-preview`).
- **`--repair-model`** – Override primary repair model (default: `gemini-3.5-flash-lite`).

#### API key options

- **`--api-key` / `--api-keys`** – Google API Key or comma-separated pool of keys (overrides `GOOGLE_API_KEY` / `GOOGLE_API_KEYS` in `.env`).

### Example invocations

```bash
# Standard studio dubbing
python -m app.cli --input video.mp4 --output dubbed.mp4

# Dubbing with male voice and tech context
python -m app.cli --input video.mp4 --output dubbed.mp4 --gender male --context tech

# Dubbing with Demucs vocal removal and custom bed
python -m app.cli --input video.mp4 --output dubbed.mp4 --vocal-removal demucs --bed-db -28.0

# Resuming an interrupted studio job
python -m app.cli --input video.mp4 --output dubbed.mp4 --resume

# Re-running a finished job into another language, reusing Source/Transcribe/Segment
python -m app.cli --rerun my-video --target-lang es

# Re-running with a different voice, keeping the translation too
python -m app.cli --rerun my-video --voice kore
```

## Re-running a job with new parameters

`--resume` is blind to parameters: the cache is keyed on stage completion alone,
so `--resume --target-lang es` on a finished Persian job hands back the Persian
translation. Re-running exists to fix that, and it works in three steps.

**1. The job records what it was asked for.** `JobManifest.params` is a snapshot
of the re-runnable parameters, written by `run_studio_job()` at the start of
every run (new, resumed or re-run). Manifests written before this field existed
fall back to the languages and output path they do carry, via
`manifest_params()`; everything else counts as genuinely unknown.

**2. Each parameter maps to the earliest stage it can influence.**
`RERUN_PARAM_STAGE` in `app/orchestration/rerun.py` is the whole policy:

| Change | Re-runs from | Keeps |
|---|---|---|
| `--source-lang`, `--transcribe-model` | `TRANSCRIBED` | Source |
| `--context` | `SEGMENTED` | Source, Transcribe |
| `--target-lang`, `--translation-model`, `--repair-model` | `TRANSLATED` | Source, Transcribe, Segment |
| `--voice`, `--gender`, `--tts-strategy`, `--tts-model` | `TTS_PARTIAL` | …and Translate |
| `--bed-db`, `--dialogue-db`, `--vocal-removal`, `--mute-speech` | `MIXED` | …and TTS/Align/Time |
| `--output` | `RENDERED` | everything but the mux |

`plan_rerun()` takes the **earliest** stage across all changed parameters.
Because the map is monotonic in `STAGE_ORDER`, one rule composes correctly: a
`--context` change also lands on TTS, because `SEGMENTED` is upstream of it and
`h_segmented` is what swaps in the context-matched voice.

**3. The derived files are deleted, not just un-marked.** This is the part that
is easy to get wrong. `prune_stages()` only rewrites `completed_stages`, but
`h_aligned` reloads `alignment/target-transcript.json` when it exists and
`h_timed` reuses `mix/segment-timing.json`. Re-running into a new language with
only the manifest pruned aligns the new audio against the previous language's
words and produces a confidently wrong result. `invalidate_stage_artifacts()`
deletes each pruned stage's outputs, and `reset_project_derived()` clears
`target_text` / audio / alignment fields in `project.json` and restamps
`project.target_language` — otherwise `is_stage_complete("TRANSLATED")` passes on
stale text and the translator is never asked again.

`project.json`, `transcript/words.json` and `source/audio.wav` are never
touched: the segmentation and the source timeline survive every re-run.

### Rules callers must respect

- **"Not supplied" must stay distinguishable from "supplied the same value".**
  Every re-runnable CLI flag therefore defaults to `None`, not to its documented
  value, and `_run_studio_mode` applies the real default for a brand new job.
  Without this, passing the recorded value through unchanged would look like a
  change and re-translate the whole script. The Studio's re-run form does the
  same thing by diffing against the values the form was prefilled with.
- **A re-run with nothing changed is refused**, not silently paid for. It has to
  be asked for explicitly with `--from-stage`.
- **`--from-stage` fails closed.** A requested stage *later* than a change
  requires is ignored in favour of the earlier one, and the response says so
  (`ignored_from_stage`). Honouring it would keep the old translation and re-mix
  it — a Persian video the user believes is Spanish.
- **`resume_job()` reads the recorded params too.** It used to rebuild the
  request from just the input path and two languages, which silently reset voice,
  gender, context and mixing knobs to their dataclass defaults — a resume of a
  `--voice puck` job came back as `fa-narrator-01`. Both paths now go through
  `_request_from_manifest()`.
- **A re-run is not gated by `confirm`.** It is recoverable: the stages it
  invalidates are rebuilt from the cached Source/Transcribe/Segment artifacts.
  Only delete is irreversible, so only delete takes the type-to-confirm gate.
  It does overwrite the rendered output and spend quota, so the Studio's Re-run
  button uses the ordinary two-click `armConfirm` pattern.
- **`preview_rerun()` must stay side-effect free.** The Studio form calls it on
  every field change, so it deletes nothing, starts nothing, and does not log as
  if it re-ran. `preview_rerun` and `rerun_job` must return the same plan;
  `test_preview_reports_the_same_plan_as_the_real_rerun` pins that.

### Where the logic lives

| File | Role |
|---|---|
| `app/orchestration/rerun.py` | `RERUN_PARAM_STAGE`, `plan_rerun()`, `invalidate_stage_artifacts()`, `reset_project_derived()` — pure policy, no HTTP |
| `app/studio/application.py` | `preview_rerun()`, `rerun_job()`, `rerun_job_sync()`, `_request_from_manifest()` |
| `app/orchestration/manifest.py` | the `params` field, written by `run_studio_job()` |

`app/cli.py` and `app/studio/server.py` reach all of it through
`StudioApplication`, per the architecture boundary test.

## Duplicating a job

`--duplicate <job-id>` is a fork: it copies a job into a **new** job and runs the
re-run there. The original is never written to — not its manifest, not its
artifacts, not its source video, not its rendered output. Every parameter, stage
and guard from [Re-running a job](#re-running-a-job-with-new-parameters) applies
unchanged, because a duplicate *is* a re-run; the only difference is which
directory it happens in.

```bash
python -m app.cli --duplicate my-video --target-lang es              # -> my-video-copy
python -m app.cli --duplicate my-video --as my-video-spanish --voice kore
```

### Only the reusable half is copied

`kept_artifact_paths()` is the mirror image of the invalidation list: it copies
the artifacts of the stages *before* the re-run point and skips the rest. Copying
`tts/`, `alignment/`, `mix/` and `output/` only to have them pruned again would
waste both the copy and the disk. `project.json` is always copied — it carries the
segment list and the immutable source timeline. A copy re-running from
`TRANSLATED` therefore inherits exactly `source/audio.wav`,
`transcript/words.json`, `transcript/segments.json` and `project.json`.

Note that `_STAGE_ARTIFACTS` records `tts`, `alignment` and `mix` as whole
directories, so the copy loop must use `shutil.copytree` for those, not
`copy2`.

### HARD RULE: a duplicate must be self-contained in its media paths

This is the one part of duplication that is genuinely subtle, and it is a
correctness rule, not a style preference.

`delete_job()` deletes, unconditionally:

- `manifest.input_path` — the source video (`app/studio/application.py`)
- any file in `<base>/uploads` whose stem is the job id **or whose name matches
  `manifest.input_path`**
- `manifest.output_path`
- every `<input_stem>_dubbed.{mp4,mkv,webm,mov,avi}` next to the source

So a copy that simply pointed at the original's media would turn *"delete my
experiment"* into *"delete the original's source video and output"*. Deleting the
copy must cost the original nothing — that is the entire point of a fork.

`_fork_media_paths()` therefore gives every copy:

- **its own source video** at `<base>/uploads/<copy-id><ext>`, created with
  `os.link()` where the filesystem allows it and `shutil.copy2()` otherwise. A
  hard link is free and unlink-safe: removing one name leaves the other's bytes
  intact. The fallback is a real copy, so correctness never depends on the
  filesystem.
- **its own output path**, always distinct, because `run_studio_job` copies the
  rendered result to it and would otherwise overwrite the original's video.

There is a second, quieter trap here. A copy's request is built from the
*original's* merged parameters, which still record the original's
`output_path`; unless that is replaced, the copy's request wins and the render
lands on the original's file. `plan.merged["output_path"]` is overwritten with
the forked path in `_prepare_duplicate()`. Two tests pin this:
`test_the_copys_request_never_carries_the_originals_output_path`, and
`test_a_duplicate_does_not_overwrite_the_originals_output` in
`tests/unit/test_rerun_pipeline.py`, which compares the original's output bytes
before and after a real run.

#### Media ownership for URL jobs

Jobs ingested from a source URL follow the exact same ownership model:
- The downloaded source video is placed at `<base>/uploads/<job_id>.mp4`, ensuring this job exclusively refers to it (note: the container may be WebM/MKV if yt-dlp selected those streams, but ffprobe and FFmpeg inspect headers rather than extensions).
- `delete_job()` unlinks `<base>/uploads/<job_id>.mp4` alongside any matching upload stems and `<input_stem>_dubbed.*` targets.
- Duplicating a URL job gives the copy its own media paths via `_fork_media_paths()` (hard-link or copy to `<copy_id>.mp4`). Deleting the duplicate never removes the original's source or output, and vice versa.
- Downloads never repeat on `--resume`, `--rerun`, or `--duplicate`:
  - `--resume`: skips download if the input exists, passes `probe_media`, and matches the recorded URL; fails with an error if the URL differs or the file is missing (never silently downloads over existing files).
  - `--rerun` and `--duplicate`: NEVER invoke `yt-dlp` or download. They operate strictly on the existing cached source and artifacts.

### What else the copy inherits

- `manual_overrides` — the approved-alignment decisions. They are QA effort, and
  a fork exists to try something new while keeping that judgement.
- `completed_stages` / `stage_artifacts`, **filtered** to the kept stages, so the
  copy only claims stages it actually has files for. A copy of a job that failed
  at `ALIGNED` is not marked failed: `status` reflects the last kept stage and
  `failed_stage`/`error` are cleared, while the original keeps its failure.
- `input_sha256` — same bytes, so the runner's input-hash check accepts the copy.
- The original's *requested* parameters, so a voice-only duplicate keeps the
  voice rather than resetting to a default.

## Web Studio

A local web UI is served alongside the CLI:

```bash
python -m app.studio              # http://127.0.0.1:8765
python -m app.studio --port 9000 --job-dir .dub
```

The frontend is plain HTML/CSS/JS in `app/studio/static/` — no build step, no bundler, no preprocessor. `app/studio/server.py` (stdlib `ThreadingHTTPServer`) serves `/static/*` straight from disk, so `studio.css` and `studio.js` keep their names.

### HTTP routes

| Route | Purpose |
|-------|---------|
| `GET /api/jobs` | All job statuses, read from on-disk manifests |
| `GET /api/jobs/<id>` | Full job snapshot (stages, artifacts, models, errors) |
| `GET /api/jobs/<id>/segments` | Per-segment transcript, alignment and timing data |
| `GET /api/jobs/<id>/events` | SSE stage stream (snapshot first, then live events) |
| `GET /media/<id>/<artifact>` | Artifact streaming with HTTP Range support |
| `POST /api/jobs` | Start a job (accepts either `input_path` or `source_url`; exactly one required) |
| `POST /api/jobs/<id>/rerun` | Re-run with new parameters; the body is the override set (see above). Recoverable, so no `confirm` |
| `POST /api/jobs/<id>/rerun-preview` | Same body, but read-only: reports the plan without deleting or starting anything |
| `POST /api/jobs/<id>/duplicate` | Fork into a new job and re-run the copy. Body is the override set plus optional `new_job_id` |
| `POST /api/jobs/<id>/duplicate-preview` | Same body, read-only: also reports the new job's id and what would be copied |
| `POST /api/jobs/<id>/{pause,resume,cancel}` | Job lifecycle |
| `POST /api/jobs/<id>/delete?confirm=<id>` | Irreversible — requires confirmation (below) |
| `DELETE /api/jobs/<id>?confirm=<id>` | Irreversible — requires confirmation (below) |
| `POST /api/jobs/<id>/segments/<seg>` | Save a translation (invalidates that TTS chunk) |
| `POST /api/jobs/<id>/segments/<seg>/{override,regenerate}` | Alignment recovery |
| `GET /api/config` | Non-secret, editable configuration (never exposes API keys) |
| `POST /api/config` | Validate and persist settings to `.env` |
| `GET /api/inspect?path=` | Pre-flight media probe and TTS quota estimate |

`GET`/`POST /api/config` are backed by `StudioApplication.get_settings()` / `.update_settings()`. Writes go through `app.config.update_env_file()`, which preserves comments and unrelated keys, and the allowed key set (`SETTABLE_ENV_KEYS`) deliberately excludes every secret. Client-supplied job titles are turned into directory names by `sanitize_job_id()`.

### Segment fit classification

The UI derives a good/tight/overflow badge from the pipeline's own timing decisions in `app/media/timing.py` — `accept` (≤5%) → good, `atempo` (≤10%) → tight, `rewrite` (≤20%) and `regenerate` (>20%) → overflow, plus a manual-override state. Nothing is hard-coded.

### Request-origin & Host protection on mutating routes

To protect against cross-site request forgery (CSRF) and DNS rebinding attacks on mutating operations:
- All state-changing routes (`POST` and `DELETE`, including the legacy `POST /api/jobs/<id>/delete` alias) validate `Host` and `Origin` headers before execution.
- The `Host` header must match one of the server's own addresses: loopback names (`127.0.0.1`, `localhost`, `[::1]`) plus the actual bind address, each with the server port. Mismatched or foreign `Host` headers receive HTTP 403 (`code: "forbidden_host"`).
- If an `Origin` header is present, it must be `http://` plus an allowed host as above; foreign origins receive HTTP 403 (`code: "forbidden_origin"`). A missing `Origin` header is allowed (for curl, scripts, tests).
- Read-only `GET` routes, SSE live events, and media streaming are unaffected.

## Testing instructions

- Test runner: `pytest` (configured via `[tool.pytest.ini_options]` in `pyproject.toml`).
- Run the full suite: `pytest`
- Run a single test file: `pytest tests/unit/test_config.py`
- Run tests matching a keyword: `pytest -k "test_name"`
- Integration tests (live/external-service) are marked `integration` and skipped without credentials: `pytest -m "not integration"` to exclude them.
- The `tests/` directory is organized as `unit/`, `integration/`, `spike/`, and `manual/`.
- Ensure the suite is green before committing.

### HARD RULE: never verify destructive actions against real job data

Any manual or scripted verification of a destructive Studio action — **cancel,
delete, segment regenerate, alignment override, re-run, duplicate** — **must** run
against a job created in a temporary, throwaway `--job-dir`. It is not acceptable
to point one at a real job on disk, no matter how the check is framed
(screenshot, smoke test, click-through, "just confirming the button works").

This is a hard rule, not a guideline. `StudioApplication.delete_job()` hard-
unlinks the job directory, the source video, and the rendered output via
`Path.unlink()`, which does **not** go to the Recycle Bin. There is no undo and
no `.dub.trash` fallback. A real dubbing job represents paid API spend and
manual QA decisions that cannot be reconstructed.

Required practice:

- Point the server at a scratch directory: `python -m app.studio --job-dir
  <temp-dir> --port <free-port> --no-browser`. Build the job with
  `scripts/build_studio_fixture.py <temp-dir>`, which writes through the app's
  own `save_manifest()` / `save_project()` writers. Delete the scratch
  directory when finished.
- **A throwaway job dir does not mean a throwaway API bill.** The Studio server
  loads the real `GOOGLE_API_KEY` from `.env` regardless of `--job-dir`, so a
  *submitted* re-run against a fixture spends real quota. A scratch directory
  protects the job data, not the account. To exercise the re-run wiring without
  paying, use the read-only `POST /api/jobs/<id>/rerun-preview`, or drive
  `rerun_job` from a test with fake providers
  (`tests/unit/test_rerun_pipeline.py` does this through the real runner). Never
  assume "it's only a fixture" before pressing the button.
- **Fail closed, not open.** If a verification needs to intercept destructive
  requests, use `scripts/studio_destructive_guard.js` — never a hand-rolled
  `fetch` stub that falls through to the real network on a pattern miss. That
  exact mistake destroyed a real job: a stub expecting `POST .../cancel` and
  `POST .../delete` did not match the real `DELETE /api/jobs/<id>`, so the
  request passed straight through to the server.
  The guard requires an explicit `expect` list, intercepts what matches, and
  **throws on anything else before it touches the network**. A destructive
  request is always either intercepted or refused — `passthrough` is powerless
  over destructive methods, so a broad pattern cannot smuggle one through.
  Behaviour is covered by `tests/unit/test_studio_destructive_guard.py`.
- A test or script that stubs the network to intercept destructive calls must
  assert that the stub was actually reached. A stub that was never called, or
  that was bypassed, is a silent pass and a future incident.

### HARD RULE: deleting a job requires confirmation at the endpoint

`delete_job()` hard-unlinks the job directory, the source video and the
rendered output via `Path.unlink()` — no Recycle Bin, no undo. The browser-side
guard above protects *one* caller (a scripted check in a page). It does not
protect the endpoint, which is how the original incident actually happened: a
script sent a bare `DELETE /api/jobs/<id>` and the server deleted the job.

So both delete routes reject the request unless the job id is echoed back
exactly in the `confirm` query parameter:

- `DELETE /api/jobs/<id>?confirm=<id>`
- `POST /api/jobs/<id>/delete?confirm=<id>` (the legacy alias the client falls
  back to — gated identically, or the requirement is bypassable with `-X POST`)

Rules that callers must respect:

- The comparison is strict equality: **no trimming, no case folding, no prefix
  matching**. `""`, `" "`, `"Demo"`, `"demo_job-42"` and `"Demo_Job-42 "` are all
  refused. The server side is `delete_confirmation_matches()` in
  `app/studio/server.py`; the client side is `studio_delete_confirm.js`. They
  implement the same rule and must not drift, or the server will silently accept
  confirmations the UI refused.
- A missing parameter is a `400` with `code: "delete_confirmation_required"`; a
  wrong one is a `400` with `code: "delete_confirmation_mismatch"`. Both are
  checked **before** the job is looked up, so an unconfirmed caller cannot use
  the response to discover which jobs exist.
- **Cancel is deliberately not gated.** `POST /api/jobs/<id>/cancel` stops the
  pipeline but leaves every completed stage cached and the job resumable. Do
  not add friction there; only delete is irreversible.
- The parameter name is a contract across two languages. `DELETE_CONFIRM_PARAM`
  (Python) and `CONFIRM_PARAM` (JS) are pinned against each other by
  `test_param_name_matches_the_client`, because a silent rename on either side
  breaks every delete.
- `StudioApplication.delete_job()` itself is **not** gated, on purpose: direct
  Python callers (tests, tooling) should not need an HTTP round trip. The gate
  belongs at the edge, in the request handler.

To delete a job programmatically, send the id twice:
`curl -X DELETE "http://127.0.0.1:8765/api/jobs/<id>?confirm=<id>"` — and
point it at a throwaway `--job-dir` per the rule above.

Coverage: `tests/unit/test_studio_delete_confirm_server.py` (endpoint, no
browser) and `tests/unit/test_studio_delete_confirm.py` (the client rule and
its wiring).

## Robustness and error handling

### API key eviction policy
- In-process eviction only (`ApiKeyPool.invalidate_key(key)`); never modifies `.env` or disk files.
- What evicts:
  - HTTP 401 / `UNAUTHENTICATED` always evicts.
  - HTTP 400 / `INVALID_ARGUMENT` evicts ONLY when structured error reason indicates an invalid key (`API_KEY_INVALID`, `API_KEY_EXPIRED`, `API_KEY_REVOKED`, `API_KEY_DISABLED`) or the error message contains an explicit invalid key phrase (e.g. `"api key not valid"`, `"api_key_invalid"`, `"api key expired"`, `"api key has been disabled"`, `"api key was reported as leaked"`). Plain 400 without key-specific reason never evicts.
  - HTTP 403 / `PERMISSION_DENIED` does NOT evict by default (treated as a candidate model or regional limit). It evicts ONLY if the error message explicitly indicates the key is leaked, disabled, or revoked.
- What never evicts: HTTP 429 / `RESOURCE_EXHAUSTED` (handled strictly by key rotation and QuotaPlanner, never evicts).
- Empty-pool behavior: When all keys in the pool are evicted or when accessing an empty pool, `AuthenticationError("All API keys in the pool were rejected as invalid")` is raised immediately instead of an `IndexError` or generic error.

### Transient retry semantics & numeric defaults
- Semantics: RETRIES (additional attempts after initial failure), not total attempts.
- Triggers: Transient errors per `is_transient_error()`: HTTP 500, 502, 503, 504, status tokens `UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`, transport connection drops/timeouts (`httpx.TransportError`, `httpx.TimeoutException`, `ConnectionError`, `SessionError`). 429 is never retried as transient.
- Numeric defaults:
  - `DEFAULT_MAX_RETRIES_PER_PAIR = 2` (at most 2 retries per (model, key) pair).
  - `DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES = 5` (at most 5 transient retries total across all models and keys per `run()` / `run_async()` call).
  - `DEFAULT_INITIAL_DELAY = 1.0` seconds.
  - `DEFAULT_BACKOFF_FACTOR = 2.0`.
  - `DEFAULT_MAX_DELAY = 30.0` seconds.
  - `DEFAULT_JITTER_RATIO = 0.5` (jitter up to 50% added to base delay).
- Fallback & cap behavior: When per-pair retries are exhausted (2 retries) or total cap is reached (5 retries), the loop gives up on that model and falls through to the next candidate model. Once the total cap of 5 is reached, remaining models are tried with zero further retries.
- Per-call reset: Total transient retry counter resets to 0 at the start of each `run()` / `run_async()` call, even on reused `RetryLoop` instances.

### Subprocess credential redaction allowlist
- `redact_cmd(cmd)` in `app/util/process_manager.py` sanitizes command lines in both `--flag value` and `--flag=value` formats before passing them to logs, `CompletedProcess.args`, `CalledProcessError.cmd`, and `TimeoutExpired.cmd`.
- Redaction allowlist: `--api-key`, `--token`, `--password`, `--username`, `--video-password`, `--ap-password`, `--ap-username`, `--cookies`, `--cookies-from-browser`, `--header`, `--add-header`, `--proxy`.
- Explicit allowlist only: no substring heuristics or short flags (flags like `--keyframe-interval` and `-p 8765` are preserved intact). Returns a new list without mutating the input.

### yt-dlp output and URL scrubbing
- Subprocess execution logs, manifest status/error strings, and HTTP error responses never expose raw `yt-dlp` output or unscrubbed URLs.
- `redact_url(url)` preserves the scheme, host, path, and YouTube `v` parameter while replacing sensitive query tokens and parameters with `***` (e.g., `token=***`).
- `scrub_text(text)` finds any embedded URLs in process stdout/stderr and applies URL redaction to ensure no signed streaming URLs or credentials leak to logs or the UI.
- Newer yt-dlp versions may require a JavaScript runtime for some YouTube extractors (`--js-runtimes`). `build_ytdlp_command` uses `--ignore-config`, so per-user config cannot enable it automatically. If this becomes a real problem, the change is either an explicit `--js-runtimes` in `build_ytdlp_command` or a controlled env var, decided in a separate change.

### Structured failure metadata
- Structured failure metadata is written to `manifest.failure` via `app.errors.to_failure_dict`. The legacy `exc.code` attribute on `ApplicationError` subclasses is NOT the source of truth for the structured code; new code must use `to_failure_dict(exc)` or `manifest.failure`.

## Code style

- Linter and formatter: configured via `.ruff.toml` (`line-length = 120`, `target-version = "py311"`, selected rules: `E, F, W, I, UP`, ignoring `E501`). Format with `ruff format .` and check with `ruff check .`.
- Type checking: configured via `[tool.mypy]` in `pyproject.toml` (`python_version = "3.11"`). Modules in `app/` with pre-existing typing gaps are tracked as baseline overrides (`[[tool.mypy.overrides]]` with `ignore_errors = true`) to be resolved incrementally over time (reduced from 12 to 10 overrides after resolving `app.providers.retry` and `app.util.process_manager`). Check with `mypy app/`.
- Repository formatting commits are recorded in `.git-blame-ignore-revs`. Run `git config blame.ignoreRevsFile .git-blame-ignore-revs` to make `git blame` ignore bulk style revisions.
- Use `pytest` for tests; `pytest-asyncio` with `asyncio_mode = "auto"` is configured, so async tests need no explicit decorator for async test functions.
- Test file naming convention: `test_*.py`.
- Package layout: `app/` contains all application modules; `app/domain/`, `app/tts/`, `app/alignment/`, `app/transcription/`, `app/translation/`, `app/quality/`, `app/media/`, `app/orchestration/`, `app/studio/` are subpackages.

## PR / commit instructions

- No formal PR template or branch convention documented yet.
- Required pre-commit checks (confirm all are clean before committing):
  - `ruff check .`
  - `ruff format --check .`
  - `mypy app/`
  - `pytest -m "not integration"`

## Security considerations

- Never commit `.env` — it contains real API keys and is in `.gitignore`.
- `.env.example` is the safe template to commit.
- `fixtures/` and `jobs/` directories are in `.gitignore` (contain test media and output artifacts).
- `GOOGLE_API_KEY` is the primary secret; never log or expose it.

## Key files to know

| File | Purpose |
|------|---------|
| `dub.py` | CLI entry point |
| `app/cli.py` | Argument parsing and main loop |
| `app/config.py` | Environment variable loading |
| `app/studio/application.py` | Studio application facade |
| `app/orchestration/runner.py` | Orchestration runner |
| `app/orchestration/manifest.py` | Job manifest: stage cache, artifacts, recorded params |
| `app/orchestration/rerun.py` | Which stages a parameter change invalidates, and what to delete or keep |
| `app/media/mixing.py` | Audio mixing and ducking engine |
| `app/tts/service.py` | TTS service abstraction |
| `app/translation/service.py` | Translation service |
| `app/transcription/service.py` | Transcription service |
| `pyproject.toml` | Package manifest, pytest config, dependencies |
