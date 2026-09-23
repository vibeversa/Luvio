# AGENTS.md

## Project overview

`youtube-dub` is a Python CLI tool that dubs MP4 videos by translating audio to Persian using Gemini Live Translation. The entry point is `dub.py` (which imports `app.cli.main`). Source lives in `app/`, tests in `tests/`. The project is a single package (not a monorepo).

## Setup / dev environment

- Requires Python 3.11+ and FFmpeg installed and available in PATH.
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

- **`--input` / `-i`** – Path to the input MP4 video file (required).
- **`--output` / `-o`** – Path to the output dubbed MP4 file (required).

#### Pipeline & execution options

- **`--mode`** – Choose between `studio` (full pipeline) or `fast` (live-stream preview + global stretch).
  - `studio` – Segmented quality pipeline: STT → translate → TTS → align → mix → mux.
  - `fast` – Live-translate streaming preview plus global audio stretching.

#### Job management

- **`--job-dir`** – Durable job directory for manifest and cached artifacts (default: `<output>.job`).
- **`--resume`** – Resume an existing job from its last completed stage, reusing cached artifacts.
- **`--force-stage`** – Re-run from a specific stage (e.g., `TRANSLATED`, `TTS_PARTIAL`, `MIXED`); drops earlier stages from the cache.

#### Language & content context

- **`--source-lang` / `--source-language`** – Override source language (default: `en` / detected).
- **`--target-lang` / `--target-language`** – Override target language (default: `fa` / from config).
- **`--context`** – Video content genre: `auto` (detect from transcript), `course`, `comedy`, `tech`, `documentary`, `story`, `vlog`.

#### Voice & TTS options

- **`--voice`** – TTS voice profile ID (default: `fa-narrator-01`). Options: `fa-narrator-01`, `narrator`, `fa-male-01`, `fa-female-01`, `male`, `female`, `puck`, `charon`, `fenrir`, `kore`, `aoede`.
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

# Fast live-translate preview
python -m app.cli --input video.mp4 --output dubbed.mp4 --mode fast
```

## Testing instructions

- Test runner: `pytest` (configured via `[tool.pytest.ini_options]` in `pyproject.toml`).
- Run the full suite: `pytest`
- Run a single test file: `pytest tests/unit/test_config.py`
- Run tests matching a keyword: `pytest -k "test_name"`
- Integration tests (live/external-service) are marked `integration` and skipped without credentials: `pytest -m "not integration"` to exclude them.
- The `tests/` directory is organized as `unit/`, `integration/`, and `spike/`.
- Ensure the suite is green before committing.

## Code style

- Python project following standard conventions. No explicit linter/formatter config file exists (no `.flake8`, `.prettierrc`, `ruff.toml`, etc.).
- Use `pytest` for tests; `pytest-asyncio` with `asyncio_mode = "auto"` is configured, so async tests need no explicit decorator for async test functions.
- Test file naming convention: `test_*.py`.
- Package layout: `app/` contains all application modules; `app/domain/`, `app/tts/`, `app/alignment/`, `app/transcription/`, `app/translation/`, `app/quality/`, `app/media/`, `app/orchestration/` are subpackages.

## PR / commit instructions

- No formal PR template or branch convention documented yet.
- Always run `pytest` before committing to confirm the suite is green.
- Update `verify_done.py` if you add new source files to the `app/` package.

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
| `app/pipeline.py` | Core dubbing pipeline |
| `app/segment_pipeline.py` | Segment-mode pipeline |
| `app/orchestration/runner.py` | Orchestration runner |
| `app/tts/service.py` | TTS service abstraction |
| `app/translation/service.py` | Translation service |
| `app/transcription/service.py` | Transcription service |
| `pyproject.toml` | Package manifest, pytest config, dependencies |
| `verify_done.py` | Verification script for required files |
