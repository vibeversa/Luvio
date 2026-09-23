# Studio UI Phase 0 Verification Report

This document records the findings from the Phase 0 audit of `youtube-dub` before implementing the Local Web Studio UI.

---

## 1. Full V2 Stage Machine (`app/orchestration/runner.py`)

The V2 pipeline runs sequentially through 10 stages governed by `STAGE_ORDER` (`app.domain.enums.STAGE_ORDER`) and `run_stages`:

| Stage | Handler | Key Actions | Artifacts Produced & Registered |
|---|---|---|---|
| **`SOURCE_READY`** | `h_source_ready` | Validates input video via `validate_source`, extracts audio to WAV (16kHz mono), performs voice/gender matching via `detect_speaker_voice`, runs `QuotaPlanner().plan()`. | `source/audio.wav` (`audio`) |
| **`TRANSCRIBED`** | `h_transcribed` | Runs `source_transcriber.transcribe()` (Gemini STT), extracts word timestamps. | `transcript/words.json` (`transcript`) |
| **`SEGMENTED`** | `h_segmented` | Groups words into sentence-level segments (`words_to_segments`), runs `classify_video_content` (context genre, tone, vibe), creates `DubbingProject`. | `transcript/segments.json`, `project.json` (`project`) |
| **`TRANSLATED`** | `h_translated` | Translates project segments to Persian using context instructions and speaker vibe. | `translation/translation.json` (`translation`), `project.json` (`project`) |
| **`TTS_PARTIAL`** | `h_tts` | Plans chunk boundaries (`plan_chunks`), checks `QuotaLedger`, synthesizes chunk WAV files, validates each chunk exists and is >44 bytes. | `tts/<chunk_id>.wav` (`tts:<chunk_id>`) |
| **`ALIGNED`** | `h_aligned` | Concatenates chunk WAVs, transcribes target Persian audio, aligns target words to segments (`align_segments`), validates confidence >= 0.50, splits audio into per-segment WAVs. | `alignment/target-transcript.json` (`target_transcript`), `alignment/segments/<id>.wav`, `project.json` (`project`) |
| **`TIMED`** | `h_timed` | Detects overlong segments (> safe collision window or > 1.15x source duration), performs concise re-translation & re-dubbing with repair model if needed, computes stretch ratios, applies FFmpeg `atempo` (`fit_segments_atempo`), flags rewrites/regenerations. | `mix/segment-timing.json` (`timing`), `mix/fitted/<id>.fitted.wav`, `project.json` (`project`) |
| **`MIXED`** | `h_mixed` | Onset-aligned segment placement, renders dialogue track (`mix/dialogue.wav`), extracts bed audio (`mix/background.wav`, runs Demucs vocal separation if enabled), ducks bed under speech windows, mixes final audio. | `mix/mixed.wav` (`mixed`) |
| **`RENDERED`** | `h_rendered` | Stream-copies source video and muxes with `mix/mixed.wav` into `output/final.mp4` with audio bitrate, language tag, and metadata. Validates audio/video quality gates. | `output/final.mp4` (`final`) |
| **`COMPLETED`** | (terminal) | Validates that `final.mp4` exists, copies to `final_destination` if specified, appends `COMPLETED` to `manifest.completed_stages`, sets status to `COMPLETED`. | `output/final.mp4` |

---

## 2. Manifest & Artifact Verification (`app/orchestration/manifest.py`)

### Findings:
- In `app/orchestration/manifest.py`:
  - `mark_stage_complete`: Validates each specified artifact via `_validate_artifact()` (checking non-zero size, valid JSON for `.json`, valid RIFF/WAV headers and frames for `.wav`). Records relative paths in `manifest.stage_artifacts[stage]`.
  - `is_stage_complete`: Checks if `stage in manifest.completed_stages`. If `manifest.stage_artifacts.get(stage)` exists, it re-validates `all(_validate_artifact(Path(job_dir) / rel) for rel in refs.values())`.
- **Known gaps identified**:
  1. If `manifest.stage_artifacts.get(stage)` is missing or `None`, `is_stage_complete` returns `True` based solely on the stage name presence in `completed_stages`.
  2. In `runner.py` (lines 826–829), the `COMPLETED` stage is appended directly to `manifest.completed_stages` without calling `mark_stage_complete(job_dir, "COMPLETED", {"final": "output/final.mp4"})`. Thus, if `final.mp4` is subsequently deleted, `is_stage_complete(job_dir, "COMPLETED")` still returns `True`!
  3. Legacy `app/manifest.py` (V1) only checked `stage in manifest.completed_stages`.

### Architecture Choice:
We choose **(b) Fix `is_stage_complete` and `mark_stage_complete` in `app/orchestration/manifest.py` (plus `runner.py`'s `COMPLETED` handling) AND also have `StudioApplication` defensively re-check artifacts**.
- **Rationale**: Fixing it at the source ensures both CLI (`--resume`) and Web Studio UI never operate on stale or phantom stage state if files are deleted or corrupted. Defensive checking in `StudioApplication` provides an extra layer of safety for the API and UI presentation.

---

## 3. TTS Quota Planner & Fallback Warning (`app/orchestration/quota.py`)

### Findings:
- `DEFAULT_TTS_MODEL` is `gemini-3.1-flash-tts-preview` with an RPD (requests per day) limit of 10.
- `tts_budget()` reserves 20% (ceiling of 10 * 0.20 = 2) for retries, leaving a planned daily budget of 8 requests.
- `QuotaPlanner.plan(duration_seconds, remaining=...)`:
  - Each TTS chunk targets ~165 seconds (`TTS_CHUNK_TARGET_S = 165.0`).
  - Needed chunks = `ceil(duration_seconds / 165.0)`.
  - Primary chunks = `min(needed_chunks, planned_allowance)`.
  - Fallback chunks = `needed_chunks - primary`.
  - If `fallback_tts_chunks > 0`, chunks route to `FALLBACK_TTS_MODEL = "gemini-3.8-live"`.
- `QuotaLedger` (`app/orchestration/ledger.py`) tracks actual daily usage in `.dub/quota_ledger.json`.

### UI Requirement:
The Studio UI will evaluate the quota plan before job submission (or during initial media inspection) via `StudioApplication.inspect_media(input_path)` / `StudioApplication.plan_quota(duration_s)`. If `fallback_tts_chunks > 0`, the UI will render a clear warning banner:
> ⚠️ **TTS Quota Warning**: This video requires {needed} TTS chunks, but only {primary} are available under the daily quota budget. {fallback} chunk(s) will fall back to `gemini-3.8-live`, causing an audible voice/prosody change mid-video.

---

## 4. Subprocess Execution & Process Tracking (`app/media/*.py`, `app/ffmpeg.py`)

### Findings:
- Every FFmpeg, FFprobe, and Demucs subprocess invocation uses synchronous, blocking `subprocess.run(...)`:
  - `app/media/probe.py`: `subprocess.run(cmd, ...)`
  - `app/media/extract.py`: `subprocess.run(cmd, ...)`
  - `app/media/timing.py`: `subprocess.run(cmd, ...)` (atempo fit loop)
  - `app/media/separation.py`: `subprocess.run(cmd, ...)` (Demucs)
  - `app/ffmpeg.py`: `subprocess.run(cmd, ...)`
  - `app/mixing.py`: `subprocess.run(cmd, ...)`
- In `runner.py`, these blocking calls are dispatched using `app.util.async_subprocess.run_blocking(fn, ...)`, which simply wraps `asyncio.to_thread(fn, ...)`.
- **Current process tracking status**: **NONE**.
  - No `Popen` references are stored or tracked.
  - If an asyncio task running `run_studio_job` is cancelled, the thread running `subprocess.run` keeps running until the subprocess finishes. The OS FFmpeg/Demucs process is completely orphaned and detached.

### Required Phase 3 Implementation:
- Introduce a centralized `SubprocessManager` / process registry with a cooperative `CancellationToken`.
- Wrap subprocess executions so `Popen` instances are tracked per `job_id`.
- On job cancellation:
  1. Trigger the cancellation token so stage loops stop immediately.
  2. Send `SIGTERM` / `proc.terminate()` to all active child processes registered to that job.
  3. Wait up to a short timeout (e.g., 2 seconds) and issue `proc.kill()` if still running.
  4. Ensure clean exit without orphan processes on Windows (`taskkill` / process tree cleanup if necessary).
