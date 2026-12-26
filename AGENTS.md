# AGENTS.md

## Project overview

`Luvio` (`luvio`) is a Python CLI tool and Web Studio that dubs MP4 videos by translating original audio to Persian (or other configured languages) using Gemini Live Translation and Gemini models. The entry point is `dub.py` (which delegates to `app.cli.main`). Source code lives in `app/`, tests in `tests/`. The project is a single package with a modular domain architecture.

## Setup & dev environment

- Requires Python 3.11+, FFmpeg, and yt-dlp installed and available in PATH (yt-dlp is required for `--url` video ingestion).
- The project virtual environment is `.venv`. Always use `.venv` binaries or activate the environment (`source .venv/bin/activate` on Linux/macOS, `.\.venv\Scripts\Activate.ps1` on Windows) to prevent running against system Python.
- Install the package in editable mode: `pip install -e .`
- Install development dependencies: `pip install -e ".[dev]"` (includes `pytest`, `pytest-asyncio`, `ruff`, `mypy`, `pip-tools`).
- (Optional) Install Demucs for vocal stem separation: `pip install -e ".[demucs]"`.
- Copy `.env.example` to `.env` and set `GOOGLE_API_KEY` (or `GOOGLE_API_KEYS` for a comma-separated key pool). Other env vars have defaults.

## Development commands

### Building & packaging
- Editable install: `pip install -e .`
- Build distribution packages (wheel & sdist): `python -m build`

### Linting & formatting
- Linting (Ruff): `ruff check app/ tests/` (or `make lint` for fast check on `app/`)
- Format checking: `ruff format --check app/ tests/`
- Auto-formatting: `ruff format app/ tests/`
- Static type checking (Mypy): `mypy app/` (validates 77 source files against Python 3.11 with 10 baseline overrides configured in `pyproject.toml`)
- Combined linter & test check: `make check`

### Running tests
- Test runner: `pytest` (configured in `pyproject.toml` with `asyncio_mode = "auto"`).
- Run full offline test suite: `pytest -m "not integration"` (or `make test`)
- Run single test file: `pytest tests/unit/test_config.py`
- Run single test function: `pytest tests/unit/test_config.py::TestLoadConfig::test_missing_api_key_raises_configuration_error`
- Run tests matching keyword: `pytest -k "test_name"`
- Run tests with fail-fast: `pytest -x`
- Run integration tests (external services; requires valid credentials): `pytest -m "integration"`

## High-level architecture & system design

The codebase is organized around a modular domain structure, a central application facade, a durable on-disk state machine, and a 10-stage segmented pipeline.

### Architectural layers & facade pattern

```
[CLI: dub.py / app.cli]     [Web Studio HTTP Server: app/studio/server.py]
            \                         /
             v                       v
      [StudioApplication Facade: app/studio/application.py]
             /            |               \
            v             v                v
   [Orchestration]   [Domain Models]   [Subprocess & Safety]
   - runner.py       - models.py       - process_manager.py
   - manifest.py     - enums.py        - keys.py (ApiKeyPool)
   - rerun.py                          - retry.py (RetryLoop)
   - validator.py
```

- **Application Facade (`app/studio/application.py`)**: `StudioApplication` is the central operational boundary. Both the CLI (`app/cli.py`) and the Web Studio server (`app/studio/server.py`) interact exclusively through `StudioApplication` for job creation, pausing, resuming, cancelling, re-running, duplicating, validating, inspecting media, and updating settings.
- **Architectural Boundary Enforcement**: `tests/unit/test_architecture_boundaries.py` enforces via AST parsing that `app/cli.py` and `app/studio/server.py` **never** import `app.orchestration.runner`, `subprocess`, `app.media.download`, or `app.util.process_manager` directly. All orchestration and process management flows through `StudioApplication`.
- **Durable Job Directories**: Every job is stored in a self-contained directory (`--job-dir <dir>`, default `<output>.job` or `.dub/<job_id>`). Each job directory contains:
  - `manifest.json` (`JobManifest`): Tracks pipeline execution lifecycle (`PipelineState`), `completed_stages`, intermediate `stage_artifacts` mapping, an immutable parameter snapshot (`params`), and structured error records (`failure`).
  - `project.json` (`DubbingProject`): The semantic domain model storing source audio info, transcription words/segments, target translations, speaker/voice assignments, forced alignment maps, and manual QA overrides.
  - Subdirectories caching stage artifacts: `source/`, `transcript/`, `tts/`, `alignment/`, `mix/`, `output/`.

### The 10-stage segmented pipeline (`STAGE_ORDER`)

The execution engine in `app/orchestration/runner.py` processes stages sequentially in `STAGE_ORDER`. Completed stages recorded in `manifest.completed_stages` are skipped on `--resume`:

1. **`DOWNLOADING`** (URL jobs only): Ingests remote media via `yt-dlp` using `app/media/download.py` with sanitized credentials, ambient cookies, and temporary workdirs, atomically placing it at `<base>/uploads/<job_id>.mp4`.
2. **`SOURCE_READY`**: `app/media/probe.py` extracts media stream metadata; `app/media/extract.py` extracts 16kHz mono PCM `source/audio.wav`. If vocal isolation is enabled (`--vocal-removal demucs` or `auto`), `app/media/separation.py` isolates speech from background music/ambience beds using Demucs.
3. **`TRANSCRIBED`**: Source audio transcription via Gemini (`app/transcription/`), outputting word-level timestamps to `transcript/words.json`.
4. **`SEGMENTED`**: Sentences/clauses are formed from words (`app/transcription/segmentation.py`). Video genre/context is classified (`app/content_classifier.py`), and speaker voice/gender are resolved or detected (`app/voice.py`). Saved to `transcript/segments.json` and `project.json`.
5. **`TRANSLATED`**: Whole-script and segment-level translation to target language (Persian) with context-aware prompts and diacritics resolution (`app/translation/`).
6. **`TTS_PARTIAL`**: Synthesizes speech chunks (`tts/chunk_*.wav`) using voice profiles and multi-key quota-aware retry loops (`app/tts/`, `app/keys.py`, `app/providers/retry.py`).
7. **`ALIGNED`**: Forced alignment of synthesized target audio against translated text (`app/alignment/`).
8. **`TIMED`**: Calculates segment fit against source speech windows (`app/media/timing.py`), applying duration stretching (`atempo`), rewrite suggestions, or regenerations to produce `mix/segment-timing.json`.
9. **`MIXED`**: Background bed is ducked under dubbed dialogue (or muted with `--mute-speech`) using `app/media/mixing.py` to produce `mix/mixed.wav`.
10. **`RENDERED`**: Multiplexes final audio with original video without re-encoding video stream via FFmpeg (`app/media/render.py`) into the final destination MP4.
11. **`COMPLETED`**: Final status stamp in `manifest.json`.

### Subprocess execution and cancel safety

All external binaries (`ffmpeg`, `ffprobe`, `yt-dlp`) are managed via `SubprocessManager` (`app/util/process_manager.py`):
- Jobs run with a contextual cancellation token (`current_cancel_token`); pausing or cancelling safely terminates active child processes.
- Process arguments are scrubbed using `redact_cmd` to guarantee API keys, cookies, tokens, and credentials never enter logs, exception messages, or tracebacks.

## Usage

Run the CLI with `python dub.py` or `python -m app.cli`.

### Basic command

```bash
# Standard studio dubbing from local video
python dub.py --input video.mp4 --output dubbed.mp4

# Dubbing from a URL via yt-dlp
python dub.py --url "https://www.youtube.com/watch?v=..." --output dubbed.mp4
```

### All available flags

#### Required arguments
- **`--input` / `-i`** – Path to input MP4 video file (mutually exclusive with `--url`; required unless `--rerun`, `--duplicate`, or `--validate` is used).
- **`--url`** – URL of source video to download via `yt-dlp` and dub (mutually exclusive with `--input`; required unless `--rerun`, `--duplicate`, or `--validate` is used).
  - Accepted URLs: only `http` and `https` schemes with a valid host.
  - Rejected URLs: `file:`, `ftp:`, `javascript:`, missing host, whitespace/control chars, leading dash, embedded credentials (`user:pass@`), `localhost`, and loopback/private/link-local/unspecified IP literals (`127.x`, `10.x`, `192.168.x`, `169.254.x`, `::1`, `0.0.0.0`); length capped at 2048. Fragments are stripped.
  - Downloads never repeat on `--resume`, `--rerun`, or `--duplicate`.
- **`--output` / `-o`** – Path to output dubbed MP4 file (required for `--input` and `--url`, unless `--rerun`, `--duplicate`, or `--validate` is used).

#### Authentication & download options (yt-dlp)
- **`--cookies`** – Path to Netscape-format `cookies.txt` file for yt-dlp authentication.
- **`--cookies-from-browser`** – Extract cookies from a local browser (e.g., `chrome`, `firefox`, `edge`, `brave`) for yt-dlp authentication.
- **Cookie Resolution Precedence**:
  1. CLI flags (`--cookies` / `--cookies-from-browser`)
  2. Environment variables (`DUB_COOKIES_PATH` / `DUB_COOKIES_FILE`, `DUB_COOKIES_FROM_BROWSER` / `DUB_COOKIES_BROWSER`)
  3. Default on-disk files (`.dub/cookies.txt`, `cookies.txt`, `~/.dub/cookies.txt`)
  4. Ambient browser fallback if configured.
- **JavaScript Runtimes for yt-dlp**: `build_ytdlp_command` automatically discovers `node` or `deno` on PATH and appends `--remote-components ejs:github` to satisfy YouTube challenge extractors.

#### Job management & validation
- **`--job-dir`** – Durable job directory for manifest and cached artifacts (default: `<output>.job`, or `.dub` with `--rerun`).
- **`--resume`** – Resume an existing job from its last completed stage, reusing cached artifacts.
- **`--force-stage`** – Re-run from a specific stage (e.g., `TRANSLATED`, `TTS_PARTIAL`, `MIXED`); drops earlier stages from cache.
- **`--rerun <job-id>`** – Re-run an **existing** job with new parameters, reusing stages those parameters do not affect.
- **`--duplicate <job-id>`** – Copy an **existing** job into a new one and re-run the copy, leaving the original completely untouched.
- **`--from-stage`** – With `--rerun`/`--duplicate`, re-run from at least this stage. Never honoured if later than the stage the changed parameters require.
- **`--as <name>`** – With `--duplicate`, name the new job (default: `<job-id>-copy`).
- **`--validate <job-id>`** – Standalone offline validation mode. Verifies manifest structure, project schema, audio media, and completed stage artifacts without executing pipeline stages or calling APIs. Mutually exclusive with pipeline run flags.

#### Language & content context
- **`--source-lang` / `--source-language`** – Override source language (default: `en` / detected).
- **`--target-lang` / `--target-language`** – Override target language (default: `fa` / from config).
- **`--context`** – Video content genre: `auto` (detect from transcript), `course`, `comedy`, `tech`, `documentary`, `story`, `vlog`.

#### Voice & TTS options
- **`--voice`** – TTS voice profile ID (default: `fa-narrator-01`). Options: `fa-narrator-01`, `narrator`, `fa-male-01`, `fa-female-01`, `male`, `female`, `puck`, `charon`, `fenrir`, `kore`, `aoede`. Named voices are used exactly as selected; only narrator defaults are resolved from `--gender`.
- **`--gender`** – Speaker gender: `auto` (detect from source audio), `male`, `female`.
- **`--tts-strategy`** – TTS quota routing: `quality` (best quality), `balanced` (default), `throughput` (speed).

#### Audio processing & mixing
- **`--bed-db`** – Background bed attenuation in dB under dubbed speech (default: `-28.0`).
- **`--dialogue-db`** – Dubbed dialogue volume boost in dB (default: `4.0`).
- **`--vocal-removal`** – Vocal isolation strategy: `auto` (use Demucs if installed), `demucs` (isolate vocals), `none` (keep original audio).
- **`--mute-speech`** – Mute original audio under speech windows completely instead of ducking.

#### Model overrides
- **`--translation-model`** – Override primary translation model (default: `gemini-3.8-flash`).
- **`--transcribe-model`** – Override primary transcription model (default: `gemini-3.5-transcribe`).
- **`--tts-model`** – Override primary TTS model (default: `gemini-3.1-flash-tts-preview`).
- **`--repair-model`** – Override primary repair model (default: `gemini-3.5-flash-lite`).

#### API key options
- **`--api-key` / `--api-keys`** – Google API Key or comma-separated pool of keys (overrides `GOOGLE_API_KEY` / `GOOGLE_API_KEYS` in `.env`).

#### Web Studio options
- **`--studio`** – Launch the local Web Studio UI server (default: `http://127.0.0.1:8765`).
- **`--port <port>`** – Port for Web Studio server (default: `8765`).
- **`--no-browser`** – Do not open browser automatically.

### Example invocations

```bash
# Standard studio dubbing
python dub.py --input video.mp4 --output dubbed.mp4

# Dubbing with male voice and tech context
python dub.py --input video.mp4 --output dubbed.mp4 --gender male --context tech

# Dubbing with Demucs vocal removal and custom bed attenuation
python dub.py --input video.mp4 --output dubbed.mp4 --vocal-removal demucs --bed-db -28.0

# Ingesting from URL with browser cookies
python dub.py --url "https://www.youtube.com/watch?v=..." --output dubbed.mp4 --cookies-from-browser chrome

# Resuming an interrupted studio job
python dub.py --input video.mp4 --output dubbed.mp4 --resume

# Re-running a finished job into another language, reusing Source/Transcribe/Segment
python dub.py --rerun my-video --target-lang es

# Re-running with a different voice, keeping the translation
python dub.py --rerun my-video --voice kore

# Validating offline job integrity
python dub.py --validate my-video --job-dir .dub
```

## Re-running a job with new parameters

`--resume` is blind to parameters: the cache is keyed on stage completion alone, so `--resume --target-lang es` on a finished Persian job returns the Persian translation. Re-running fixes that in three steps:

**1. The job records what it was asked for.** `JobManifest.params` is a snapshot of the re-runnable parameters, written by `run_studio_job()` at the start of every run. Manifests written before this field existed fall back to the languages and output path they carry via `manifest_params()`.

**2. Each parameter maps to the earliest stage it influences.** `RERUN_PARAM_STAGE` in `app/orchestration/rerun.py` is the mapping policy:

| Change | Re-runs from | Keeps |
|---|---|---|
| `--source-lang`, `--transcribe-model` | `TRANSCRIBED` | Source |
| `--context` | `SEGMENTED` | Source, Transcribe |
| `--target-lang`, `--translation-model`, `--repair-model` | `TRANSLATED` | Source, Transcribe, Segment |
| `--voice`, `--gender`, `--tts-strategy`, `--tts-model` | `TTS_PARTIAL` | …and Translate |
| `--bed-db`, `--dialogue-db`, `--vocal-removal`, `--mute-speech` | `MIXED` | …and TTS/Align/Time |
| `--output` | `RENDERED` | everything but the mux |

`plan_rerun()` takes the **earliest** stage across all changed parameters. Because the map is monotonic in `STAGE_ORDER`, a `--context` change also lands on TTS, because `SEGMENTED` is upstream of it and `h_segmented` swaps in the context-matched voice.

**3. Derived files are deleted, not just un-marked.** `prune_stages()` rewrites `completed_stages`, but downstream stages reload on-disk artifacts when they exist (e.g. `alignment/target-transcript.json`). `invalidate_stage_artifacts()` deletes each pruned stage's outputs, and `reset_project_derived()` clears `target_text`, audio, and alignment fields in `project.json` and restamps `project.target_language`. `project.json`, `transcript/words.json`, and `source/audio.wav` survive every re-run.

### Rules callers must respect

- **"Not supplied" must stay distinguishable from "supplied the same value".** Every re-runnable CLI flag defaults to `None`, and `_run_studio_mode` applies the real default for a brand new job.
- **A re-run with nothing changed is refused** unless explicitly asked with `--from-stage`.
- **`--from-stage` fails closed.** A requested stage *later* than a change requires is ignored in favour of the earlier one (`ignored_from_stage`).
- **`resume_job()` reads recorded params.** Both paths rebuild requests through `_request_from_manifest()`.
- **A re-run is not gated by `confirm`** because it is recoverable (rebuilt from cached Source/Transcribe/Segment artifacts). Only destructive deletion requires `confirm`.
- **`preview_rerun()` must stay side-effect free.** Called on every UI field change; deletes nothing and spends no quota.

## Duplicating a job

`--duplicate <job-id>` copies a job into a **new** job directory and runs the re-run there. The original is never modified.

```bash
python dub.py --duplicate my-video --target-lang es              # -> my-video-copy
python dub.py --duplicate my-video --as my-video-spanish --voice kore
```

### Reusable artifact copying & media path isolation

- `kept_artifact_paths()` copies only artifacts of stages *before* the re-run point.
- **HARD RULE: A duplicate must be self-contained in its media paths.** `delete_job()` deletes `manifest.input_path`, upload stems, and `manifest.output_path`. A copy pointing at the original's files would delete the original when the copy is deleted.
- `_fork_media_paths()` gives every copy:
  - **Its own source video** at `<base>/uploads/<copy-id><ext>`, using `os.link()` (hard link) where supported and falling back to `shutil.copy2()`.
  - **Its own distinct output path**, overwriting `plan.merged["output_path"]` so renders do not overwrite original output.
- **Media ownership for URL jobs**: Downloaded source videos at `<base>/uploads/<job_id>.mp4` are forked to `<copy_id>.mp4`. Deleting either job never unlinks the other's files. Downloads never repeat on `--resume`, `--rerun`, or `--duplicate`.

## Web Studio

A local web UI is served alongside the CLI:

```bash
python -m app.studio              # http://127.0.0.1:8765
python -m app.studio --port 9000 --job-dir .dub
```

Frontend: Plain HTML/CSS/JS in `app/studio/static/` (no build step or bundler). `app/studio/server.py` (`ThreadingHTTPServer`) serves assets and API endpoints.

### HTTP routes

| Route | Purpose |
|-------|---------|
| `GET /api/jobs` | All job statuses from on-disk manifests |
| `GET /api/jobs/<id>` | Full job snapshot (stages, artifacts, models, errors) |
| `GET /api/jobs/<id>/segments` | Per-segment transcript, alignment, and timing data |
| `GET /api/jobs/<id>/validate` | Offline job integrity report (manifest, project, audio, artifacts) |
| `GET /api/jobs/<id>/events` | SSE stage stream (snapshot first, then live events) |
| `GET /media/<id>/<artifact>` | Artifact streaming with HTTP Range support |
| `POST /api/jobs` | Start a job (accepts `input_path` or `source_url`; exactly one required) |
| `POST /api/jobs/<id>/rerun` | Re-run with new parameters (recoverable, no confirm required) |
| `POST /api/jobs/<id>/rerun-preview` | Read-only rerun plan preview |
| `POST /api/jobs/<id>/duplicate` | Fork into a new job and re-run copy |
| `POST /api/jobs/<id>/duplicate-preview` | Read-only duplicate plan preview |
| `POST /api/jobs/<id>/{pause,resume,cancel}` | Job lifecycle |
| `POST /api/jobs/<id>/delete?confirm=<id>` | Irreversible deletion — requires confirmation |
| `DELETE /api/jobs/<id>?confirm=<id>` | Irreversible deletion — requires confirmation |
| `POST /api/jobs/<id>/segments/<seg>` | Save translation text (invalidates that TTS chunk) |
| `POST /api/jobs/<id>/segments/<seg>/{override,regenerate}` | Alignment recovery |
| `GET /api/config` | Non-secret, editable configuration (never exposes API keys) |
| `POST /api/config` | Validate and persist settings to `.env` |
| `GET /api/inspect?path=` | Pre-flight media probe and TTS quota estimate |

### Request-origin & Host protection on mutating routes

- Mutating routes (`POST`, `DELETE`) validate `Host` and `Origin` headers before execution.
- `Host` must match server loopback names (`127.0.0.1`, `localhost`, `[::1]`) or the bound address with port. Foreign hosts receive HTTP 403 (`forbidden_host`).
- If present, `Origin` must match allowed host and `http://`. Foreign origins receive HTTP 403 (`forbidden_origin`). Missing Origin (curl, scripts, tests) is allowed.

## Testing instructions & safety rules

- Full suite: `pytest -m "not integration"`
- Single file: `pytest tests/unit/test_config.py`
- Single test: `pytest tests/unit/test_config.py::TestLoadConfig::test_missing_api_key_raises_configuration_error`
- Test organization in `tests/`: `unit/`, `integration/`, `spike/`, `manual/`.

### HARD RULE: never verify destructive actions against real job data

Any manual or scripted verification of destructive actions (**cancel, delete, segment regenerate, alignment override, re-run, duplicate**) **must** run against a temporary, throwaway `--job-dir`. Never point verification at real jobs on disk.

`StudioApplication.delete_job()` permanently deletes the job directory, source video, and rendered output via `Path.unlink()`. There is no Recycle Bin or undo.

Required practice:
- Use a scratch directory: `python -m app.studio --job-dir <temp-dir> --port <free-port> --no-browser`.
- Create fixtures with `scripts/build_studio_fixture.py <temp-dir>`, which writes valid manifests/projects via official writers.
- **Throwaway directory != throwaway API bill.** The server loads real API keys from `.env`. A submitted run against a fixture spends real quota. Use read-only preview routes (`rerun-preview`, `duplicate-preview`) or drive tests with fake providers (`tests/unit/test_rerun_pipeline.py`).
- **Fail closed, not open.** When intercepting destructive requests in tests/scripts, use `scripts/studio_destructive_guard.js` with an explicit `expect` list. Never use hand-rolled fetch stubs that fall through to the real network.

### HARD RULE: deleting a job requires confirmation at the endpoint

`DELETE /api/jobs/<id>?confirm=<id>` and `POST /api/jobs/<id>/delete?confirm=<id>` reject requests unless the job ID is echoed back exactly in the `confirm` query parameter.
- Strict equality comparison: no trimming, case folding, or prefix matching.
- Missing parameter yields `400` (`delete_confirmation_required`); mismatch yields `400` (`delete_confirmation_mismatch`). Both are checked before job lookup to prevent directory enumeration.
- Parameter name is pinned across languages: `DELETE_CONFIRM_PARAM` (Python) and `CONFIRM_PARAM` (JS).
- Direct Python calls via `StudioApplication.delete_job()` are intentionally not gated to simplify test automation.

## Robustness and error handling

### API key eviction policy
- In-process eviction only via `ApiKeyPool.invalidate_key(key)`. Never modifies `.env` or disk files.
- **What evicts**:
  - HTTP 401 / `UNAUTHENTICATED` always evicts.
  - HTTP 400 / `INVALID_ARGUMENT` evicts ONLY when structured error reason indicates an invalid key (`API_KEY_INVALID`, `API_KEY_EXPIRED`, `API_KEY_REVOKED`, `API_KEY_DISABLED`) or message matches explicit key failure strings (`api key not valid`, `api key expired`, `api key has been disabled`, `api key was reported as leaked`).
  - HTTP 403 / `PERMISSION_DENIED` does NOT evict by default (treated as regional or model candidate limit). Evicts only if message explicitly indicates key was revoked or disabled.
- **What never evicts**: HTTP 429 / `RESOURCE_EXHAUSTED` (handled by key rotation and QuotaPlanner; never evicts).
- **Empty-pool behavior**: When all keys are evicted, raises `AuthenticationError("All API keys in the pool were rejected as invalid")`.

### Transient retry semantics & numeric defaults
- Semantics: Additional retry attempts after initial failure.
- Triggers: Transient errors per `is_transient_error()`: HTTP 500, 502, 503, 504, `UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`, transport timeouts/drops (`httpx.TransportError`, `httpx.TimeoutException`, `ConnectionError`). 429 is never retried as transient.
- Numeric defaults:
  - `DEFAULT_MAX_RETRIES_PER_PAIR = 2` (max 2 retries per (model, key) pair).
  - `DEFAULT_MAX_TOTAL_TRANSIENT_RETRIES = 5` (max 5 retries total across all models/keys per call).
  - `DEFAULT_INITIAL_DELAY = 1.0` seconds.
  - `DEFAULT_BACKOFF_FACTOR = 2.0`.
  - `DEFAULT_MAX_DELAY = 30.0` seconds.
  - `DEFAULT_JITTER_RATIO = 0.5` (up to 50% randomized jitter).
- Fallback: When retries for a model are exhausted, falls back to the next candidate model. Total transient retry counter resets to 0 at the start of each `run()` call.

### Subprocess credential redaction allowlist
- `redact_cmd(cmd)` in `app/util/process_manager.py` sanitizes command lines in both `--flag value` and `--flag=value` formats before passing them to logs, `CompletedProcess.args`, `CalledProcessError.cmd`, and `TimeoutExpired.cmd`.
- Redaction allowlist: `--api-key`, `--token`, `--password`, `--username`, `--video-password`, `--ap-password`, `--ap-username`, `--cookies`, `--cookies-from-browser`, `--header`, `--add-header`, `--proxy`.
- Explicit allowlist only (flags like `--keyframe-interval` and `-p 8765` are preserved). Returns a new list without mutating the input.

### yt-dlp output and URL scrubbing
- Subprocess logs, manifest errors, and HTTP responses never expose raw yt-dlp stdout/stderr or unscrubbed URLs.
- `redact_url(url)` preserves scheme, host, path, and YouTube `v` parameter while replacing sensitive query tokens with `***`.
- `scrub_text(text)` finds embedded URLs in output and applies redaction to prevent signed streaming URLs or credentials leaking.

### Structured failure metadata
- Structured failure metadata is written to `manifest.failure` via `app.errors.to_failure_dict`. Do not rely on legacy `exc.code` attributes on exception objects; use `to_failure_dict(exc)` or `manifest.failure`.

## Code style & conventions

- Linter and formatter: configured via `.ruff.toml` (`line-length = 120`, `target-version = "py311"`, rules: `E, F, W, I, UP`, ignoring `E501`). Check with `ruff check app/ tests/` and format with `ruff format app/ tests/`.
- Type checking: configured in `pyproject.toml` (`[tool.mypy]`, `python_version = "3.11"`). Check with `mypy app/`. Pre-existing gaps are tracked via baseline overrides in `pyproject.toml` to be resolved incrementally.
- Style commits: Bulk formatting revisions are tracked in `.git-blame-ignore-revs`. Run `git config blame.ignoreRevsFile .git-blame-ignore-revs` so `git blame` skips formatting commits.
- Package layout: `app/` contains all application modules, organised by domain (`app/domain/`, `app/orchestration/`, `app/media/`, `app/transcription/`, `app/translation/`, `app/tts/`, `app/alignment/`, `app/quality/`, `app/studio/`, `app/providers/`, `app/util/`). Consult the directory tree for the specific modules in each subpackage — the `## Key files to know` table above lists the ones that require reading multiple files to understand.

## PR / commit instructions

- Always run pre-commit checks:
  1. `ruff check app/ tests/`
  2. `ruff format --check app/ tests/`
  3. `mypy app/`
  4. `pytest -m "not integration"`
- Ensure all 870+ tests pass without errors.

## Security considerations

- **Never commit `.env`** — it contains real API keys and is in `.gitignore`.
- **`.env.example` is the safe template** to commit and to reference when 
  documenting env vars.
- **`fixtures/` and `jobs/` directories are in `.gitignore`** — they contain 
  test media and pipeline output artifacts.
- **`GOOGLE_API_KEY` (and `GOOGLE_API_KEYS`) is the primary secret** — never log 
  it, never echo it in error messages, and never pass it to subprocesses without 
  going through `redact_cmd()`. See "Subprocess credential redaction allowlist" 
  above for the exact allowlist.
- **`GET`/`POST /api/config` never expose API keys.** `SETTABLE_ENV_KEYS` in 
  `app.config` deliberately excludes every secret; do not add secrets to it.

## Key files to know

| File | Purpose |
|------|---------|
| `dub.py` | CLI entry point (delegates to `app.cli.main`) |
| `app/cli.py` | Argument parsing and CLI dispatch to `StudioApplication` |
| `app/studio/application.py` | `StudioApplication` — the central operational facade |
| `app/studio/server.py` | Web Studio HTTP server (`ThreadingHTTPServer`) |
| `app/orchestration/runner.py` | Pipeline executor; runs the 10-stage `STAGE_ORDER` |
| `app/orchestration/manifest.py` | `JobManifest` — stage cache, artifacts, recorded params |
| `app/orchestration/rerun.py` | `RERUN_PARAM_STAGE`, `plan_rerun()`, artifact invalidation |
| `app/orchestration/validator.py` | `--validate` offline integrity checks |
| `app/domain/models.py` | `DubbingProject` — the semantic timeline |
| `app/domain/enums.py` | `STAGE_ORDER` and shared enums |
| `app/media/mixing.py` | Audio ducking / mixing engine |
| `app/tts/service.py` | TTS provider abstraction and voice routing |
| `app/translation/service.py` | Translation provider abstraction |
| `app/transcription/service.py` | STT provider abstraction |
| `app/util/process_manager.py` | `SubprocessManager` and `redact_cmd()` |
| `app/providers/retry.py` | `RetryLoop` — transient retry semantics |
| `app/keys.py` | `ApiKeyPool` — in-process key eviction |
| `pyproject.toml` | Package manifest, pytest config, mypy overrides |
