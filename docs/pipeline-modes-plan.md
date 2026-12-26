# Pipeline Modes & Quota-Aware Model Routing — Implementation Plan

> **Status:** Revised draft after 3 independent reviews (no code changed yet)
> **Scope:** 3 Pipeline Modes selectable in Web Studio (`New Dubbing Job`) and CLI, centralized model defaults & capability-checked fallback chains with `gemini-helium` leading translation, high-RPD routing for small tasks, Live API session recovery & sync contract, and full backward compatibility across manifest, rerun, duplicate, validation, and tests.
> **Audience:** Engineers and review agents.

---

## 0. Review Incorporation Summary

This revision integrates feedback from 3 external plan reviews. Major changes from v1:

- **Added Phase 0 (Technical Validation & Early Bugfix Gate)** before any mode refactoring: live API smoke checks for `gemini-helium` request parameters, `gemini-transcribe-live-1` timestamps, `gemini-4-live` TTS fidelity, `gemini-4-live-translate` voice/context/sync, Gemma 4 JSON schema support, and preview deprecation status.
- **Resolved Q1–Q5** (Section 7): `skipped_stages` + `mode_meta` on manifest (no fake stubs); batch STT retained for word-level alignment; capability-gated Gemma JSON extraction; split `app/voice.py` constants (ship early); **`voice` and global `context` enabled in `live_translate`**.
- **Removed "Unlimited" promises** from UI labels and quota assumptions — Live APIs remain subject to TPM, concurrency, session duration, and cost limits.
- **Added Live API session recovery, chunking, checkpointing, and audio-sync contract** for recordings > 10–15 minutes.
- **Centralized model registry + capability flags** as the single source of truth (no duplicated `MODEL_ID` / `DEFAULT_FALLBACK_MODELS` constants across files), plus drift tests and retired-ID remapping for old manifests.
- **Flagged `gemini-helium` request compatibility**: verify/update `thinking_level` vs `thinking_budget` and `temperature`/`top_p` before switching the primary translator.
- **Separated fallback chains by capability** and made rerun/duplicate invalidation **direction-aware across all 6 mode transitions**.
- **Re-verified repository grounding**: note that model IDs in `app/orchestration/quota.py` were verified against `genai.Client.models.list()` on 2026-12-26 (see `docs/google-ai-studio-models.md`), though account-level deprecations and runtime availability are still re-checked in Phase 0.

---

## 1. Goals & Non-Goals

### Goals
1. Let users choose among **3 Pipeline Modes** in Web Studio (**New Dubbing Job**) and CLI (`--pipeline-mode`):
   - `regular` — **Regular (Batch Quality, Production Baseline)**: segmented pipeline with batch STT, `gemini-helium` translation, and dedicated batch TTS.
   - `live_segmented` — **Live Segmented (Live API STT & TTS)**: segmented pipeline using Live API models where verified capable, keeping **batch word-level alignment** for dubbing sync and **clearly noting that translation shares project RPD**.
   - `live_translate` — **Live Translate (Continuous Audio-to-Audio)**: distinct product workflow using `gemini-4-live-translate` with global `context` (`system_instruction`) and optional preset `voice` (`speech_config`), while explicitly disabling per-segment editing and manual timing overrides.
2. Make **`gemini-helium` primary** for main script translation (pending Phase 0 dubbing-quality benchmark and request-config audit), followed by **`gemini-4-hydrogen`**, then **`gemini-3.8-flash`**, and remaining text models.
3. Preserve scarce 20-RPD budgets on newer models by routing **small tasks** (timing repair, rewrite, single-segment re-translation, classification, gender detection) to high-RPD models (`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, Gemma 4 31B/26B).
4. Centralize model IDs, capabilities, API surface metadata, and fallback chains in **one module** with drift detection tests.
5. Keep existing manifests, resumes, reruns, duplicates, validators, and architecture boundary tests intact.

### Non-Goals
- Removing legacy entries (`gemini-3.5-flash`, `gemini-2.5-flash`) from `ModelRegistry` without confirmation (they are excluded from **default chains** where absent from the current snapshot, not deleted from the registry).
- Treating API-key rotation as a way to multiply project-level quotas (keys in the same GCP project share project-level limits; rotation helps key-specific failures only).
- Changing destructive delete confirmation, request-origin checks, or `SubprocessManager` redaction rules.
- Running live API calls during the default offline test suite (`pytest -m "not integration"`).
- Reordering the existing 10-stage `STAGE_ORDER` enum.

---

## 2. The 3 Pipeline Modes

```mermaid
flowchart LR
  subgraph M1["1. regular (Production Baseline)"]
    direction LR
    A1["Audio Extract<br/>(FFmpeg / Demucs)"] --> A2["Batch STT<br/>gemini-3.5-transcribe"]
    A2 --> A3["Segment & Context"]
    A3 --> A4["Translate<br/>gemini-helium"]
    A4 --> A5["Batch TTS<br/>gemini-3.8-flash-tts"]
    A5 --> A6["Batch Align / Time / Mix / Mux"]
  end

  subgraph M2["2. live_segmented (Live API STT & TTS)"]
    direction LR
    B1["Audio Extract<br/>(FFmpeg / Demucs)"] --> B2["Live STT*<br/>gemini-transcribe-live-1"]
    B2 --> B3["Segment & Context"]
    B3 --> B4["Translate<br/>gemini-helium"]
    B4 --> B5["Live TTS*<br/>gemini-4-live"]
    B5 --> B6["Batch Align / Time / Mix / Mux"]
  end

  subgraph M3["3. live_translate (Continuous Workflow)"]
    direction LR
    C1["Audio Extract<br/>(FFmpeg / Demucs)"] --> C2["Chunked Live Translate<br/>gemini-4-live-translate"]
    C2 --> C3["Sync Check / Mix / Mux<br/>(FFmpeg)"]
  end
```

*\*Conditional on Phase 0 verification:*
- If Phase 0 confirms `gemini-transcribe-live-1` cannot deliver word-level timestamps needed for segmentation/sync, `live_segmented` keeps **batch STT** (`gemini-transcribe-1` / `gemini-3.5-transcribe`) and becomes purely a **Live TTS** option (potentially folded into `tts_strategy` instead of a full mode).
- If Phase 0 shows `gemini-4-live` paraphrases or drops words in recitation tests, it stays opt-in with an explicit fidelity warning and output-transcript diff check per segment.

### Model-by-stage matrix

| Stage / Task | `regular` | `live_segmented` | `live_translate` |
| --- | --- | --- | --- |
| **Source / Bed** | FFmpeg (+ optional Demucs) | FFmpeg (+ optional Demucs) | FFmpeg (+ optional Demucs) |
| **STT** | `gemini-3.5-transcribe` *(3 / 10K / 25)* — or `gemini-transcribe-1` *(30 / 100K / 300)* if promoted in Phase 0 | `gemini-transcribe-live-1` *(Live API, utterance timestamps only — see Phase 0 gate)* | Internal to `gemini-4-live-translate` (synchronized input/output transcripts available) |
| **Segment / Context** | Local + `gemini-3.5-flash-lite` | Local + `gemini-3.5-flash-lite` | No segmentation; global `context` passed via `system_instruction` |
| **Translate (Main)** | `gemini-helium` *(5 / 250K / 20)* | `gemini-helium` *(5 / 250K / 20)* | Internal to `gemini-4-live-translate` |
| **Small Tasks** *(repair, rewrite, single-segment re-translate, classify, gender detect)* | `gemini-3.5-flash-lite` *(15 / 250K / 500)* | `gemini-3.5-flash-lite` *(15 / 250K / 500)* | Not used |
| **TTS** | `gemini-3.8-flash-tts` *(3 / 10K / 10)* | `gemini-4-live` *(Live API, 65K TPM — fidelity check required)* | Internal to `gemini-4-live-translate` (speaker mirroring or preset voice via `speech_config`) |
| **Align (word-level)** | Batch STT (`gemini-3.5-transcribe` / `gemini-transcribe-1`) | **Batch STT** (never synthetic word timings from utterance-level live STT) | Skipped (continuous stream with offset/drift checks) |
| **Time (`atempo`)** | Per-segment fit | Per-segment fit | Skipped (global offset / drift guard before mixing) |
| **Mix & Mux** | FFmpeg | FFmpeg | FFmpeg |

*(Quota figures are from the user's AI Studio snapshot and represent configured reference limits, not guaranteed runtime capacity.)*

---

## 3. Model Defaults, Capabilities & Fallback Chains

### 3.1 Single source of truth
Instead of repeating `MODEL_ID` and `DEFAULT_FALLBACK_MODELS` in `config.py`, `domain/models.py`, `manifest.py`, and each provider module, define a single authoritative module (e.g., `app/orchestration/model_catalog.py` or extend `app/orchestration/quota.py`) storing per model:
- `model_id`, `display_name`, `category`
- `api_surface` (`"developer_api"` vs `"vertex_agent_platform"`), endpoint/region notes
- `rpm`, `tpm`, `rpd`, `rpm_unlimited`, `rpd_unlimited` *(reference snapshot, distinct from live runtime usage)*
- Explicit capability flags: `supports_json_schema`, `supports_audio_input`, `supports_audio_output`, `supports_word_timestamps`, `supports_live_streaming`, `supports_speech_config`, `supports_thinking_level`
- `deprecated` / `replacement_id` mapping for resuming older manifests whose saved IDs have been retired.

### 3.2 Ordered chains (separated by capability)

| Role / Capability | Primary | Fallback Chain (exact order) | Notes |
| --- | --- | --- | --- |
| **Main Translation** *(text → JSON)* | `gemini-helium` *(5 / 250K / 20)* | `gemini-4-hydrogen` *(20)* → `gemini-3.8-flash` *(20)* → `gemini-3.6-flash` *(20)* → `gemini-3-flash-preview` *(20)* → `gemini-3.5-flash-lite` *(500)* → `gemini-3.1-flash-lite` *(500)* → `gemini-2.5-flash-lite` *(20)* | **Job-level consistency:** record `model_used` per job/segment. Audit `gemini-helium` thinking/temp params in Phase 0. Check 2.5 key eligibility. |
| **Small Tasks** *(repair, rewrite, segment re-translate, classify, gender detect)* | `gemini-3.5-flash-lite` *(15 / 250K / 500)* | `gemini-3.1-flash-lite` *(500)* → `gemma-4-31b-it` *(14.4K, 16K TPM)* → `gemma-4-26b-a4b-it` *(14.4K, 16K TPM)* → `gemini-2.5-flash-lite` *(20)* | Gemma 4 fallback uses capability-gated JSON extraction if `response_json_schema` is unsupported. |
| **Batch STT** *(word-level timestamps)* | `gemini-3.5-transcribe` *(3 / 10K / 25)* | `gemini-transcribe-1` *(30 / 100K / 300)* | Phase 0 benchmarks whether `gemini-transcribe-1` (12× higher RPD) should be promoted to primary. |
| **Live STT** *(utterance-level streaming)* | `gemini-transcribe-live-1` *(Live, 50K TPM)* | `gemini-3.5-transcribe-live` *(Live, 20K TPM)* | Not interchangeable with Batch STT for alignment. |
| **Batch TTS** *(dedicated recitation, 40 RPD combined)* | `gemini-3.8-flash-tts` *(3 / 10K / 10)* | `gemini-3.8-flash-lite-tts` *(10)* → `gemini-3.1-flash-tts-preview` *(10)* → `gemini-2.5-flash-preview-tts` *(10)* | **Do NOT silently fall back to conversational Live TTS** inside a batch contract without explicit policy/warning. Verify preview retirement dates in Phase 0. |
| **Live TTS** *(conversational audio)* | `gemini-4-live` *(Live, 65K TPM)* | `gemini-3.8-live` *(65K)* → `gemini-3.8-live-extended-thinking` *(65K)* → `gemini-2.5-flash-native-audio-latest` *(1M TPM)* → `gemini-3.1-flash-live-preview` *(65K)* | Developer API vs Agent Platform IDs differ — filter by configured `api_surface`. Verify preview retirement dates in Phase 0. |
| **Live Translate** *(end-to-end audio → audio)* | `gemini-4-live-translate` *(Live, 20K TPM)* | `gemini-3.5-live-translate-preview` *(Live, 20K TPM)* | 16 kHz mono s16 PCM in → 24 kHz mono s16 PCM out. |

### 3.3 Error & fallback taxonomy
Ensure `app/providers/retry.py` and callers distinguish:
1. **Project quota exhaustion (429 RPD/RPM):** rotate model within the **same capability chain** (note: key rotation within one project does not add quota).
2. **Transient server/network errors (500/502/503/504, timeout, WebSocket drop):** retry with exponential backoff + jitter (and checkpointed reconnect for Live API).
3. **Permanent config / unsupported param / invalid model (400/404):** fail fast or skip to a capability-compatible model; never retry blindly.
4. **Auth failure (401 / revoked key):** evict key in-process per existing policy.

---

## 4. Parameter Matrix & UX Contract

| Parameter | `regular` | `live_segmented` | `live_translate` |
| --- | --- | --- | --- |
| `input_path` / `source_url`, `output_path`, `job_id`, `resume` | Active | Active | Active |
| `source_language` | Active | Active | Active / optional (auto-detect) |
| `target_language` | Active | Active | Active |
| `voice` | Active | Active | **Active** *(default: mirror original speaker; preset voice applies to **all** speakers via `speech_config`)* |
| `gender` | Active | Active | Hidden / disabled when speaker-mirroring is selected |
| `context` | Active | Active | **Active (global only)** — sent as setup-time `system_instruction` for glossaries/domain/register |
| `tts_strategy` (`quality` / `balanced` / `throughput`) | Active | Hidden / forced to explicit `force_live_tts=True` (does **not** silently flip `live_benchmark_passed`) | Hidden / disabled |
| `vocal_removal`, `bed_db`, `dialogue_db`, `mute_speech` | Active | Active | Active |
| `transcribe_model` override | Batch STT default | Live STT default *(if Phase 0 passes)* | Hidden / disabled |
| `translation_model` override | Main Translation default | Main Translation default | Hidden / disabled |
| `repair_model` override | Small Tasks default | Small Tasks default | Hidden / disabled |
| `tts_model` override | Batch TTS default | Live TTS default | Hidden / disabled |
| `gemini_model` (live-translate model) | Hidden / unused | Hidden / unused | Active (`gemini-4-live-translate`) |
| **Segment Editor / Manual Timing Overrides** | Available | Available | **Unavailable** (explicit warning banner shown *before* job creation) |

### Backend handling of inapplicable parameters
When a client submits parameters that do not apply to the chosen `pipeline_mode` (e.g., `repair_model` or `tts_strategy` in `live_translate`):
- **Policy:** Ignore them for execution, **do not** persist them as active overrides, and return an informational `ignored_params` list in rerun/duplicate previews (never silently fail or silently apply stale values).

### UI messaging rules
- Never label `live_segmented` as "Unlimited" — use **"Live API STT/TTS (subject to TPM, concurrency & session limits; translation shares project RPD)"**.
- Show a **preflight estimate** in `/api/inspect` before job creation: audio duration, expected API call count per stage, whether project RPD budget looks tight, and approximate cost/usage tier indicator (Live API ≠ free).
- Show an explicit pre-submit notice on `live_translate`: *"Continuous audio-to-audio workflow. Individual transcript editing, per-line re-translation, and manual timing overrides are unavailable in this mode."*

---

## 5. Live API Runtime Contracts

### 5.1 Session Recovery, Chunking & Checkpointing
Live API WebSocket connections have hard operational limits (documented ~10 min connection lifetime, ~15 min audio-only without context compression, 60 min max, and 120s client inactivity timeout, plus concurrent-session limits):
- **Silence-boundary chunking:** Split input audio (`source/audio.wav`, 16 kHz mono s16 PCM) into bounded chunks (e.g., ≤ 8 minutes at VAD/silence boundaries) so each chunk fits comfortably inside session limits.
- **Per-chunk checkpoints:** Save each completed output chunk (`tts/live-chunk-XXX.wav`) plus a JSON sidecar recording `{chunk_index, input_start_ms, input_end_ms, output_duration_ms, model_used, target_language}` immediately on completion.
- **Reconnect / resume:** On WebSocket drop, timeout, or cancel/resume, reconnect only from the last uncheckpointed chunk boundary — never lose completed audio or duplicate audio across reconnects.
- **Cancel safety:** Honor `current_cancel_token` inside both `sender()` and `receiver()` loops in `app/gemini.py` and the new Live STT provider.
- **Mid-stream 429/disconnect failover:** Attempt fallback to `gemini-3.5-live-translate-preview` at the **chunk boundary** (not mid-sentence), and record the actual `model_used` per chunk.

### 5.2 `live_translate` Audio Sync Contract
- **Input format:** 16 kHz, 16-bit signed mono PCM (`audio/pcm;rate=16000`).
- **Output format:** 24 kHz, 16-bit signed mono PCM, wrapped as WAV.
- **Timing & drift:** Track expected `input_duration_ms` vs `output_duration_ms` per chunk. Record drift (`output_duration_ms - input_duration_ms`) in metadata. Before mixing over the background bed:
  - Pad silence or apply bounded global `atempo` (configurable max drift threshold, e.g., warn above ±10%, clamp or warn rather than silently desyncing video).
  - Never assume skipping the `ALIGNED`/`TIMED` stages automatically yields frame-accurate sync.
- **Dedicated manifest artifact:** Store `live_translated_audio` in `manifest.artifacts` with metadata `{path, sample_rate: 24000, channels: 1, duration_ms, model_used, target_language, voice_mode, total_drift_ms}`.

### 5.3 Manifest Stage Representation (`Q1`)
- Keep `manifest.completed_stages` strictly for stages that **actually executed** (e.g. `["SOURCE_READY", "MIXED", "RENDERED", "COMPLETED"]` for `live_translate`).
- Add `manifest.skipped_stages: list[str] = field(default_factory=list)` and `manifest.mode_meta: dict[str, Any] = field(default_factory=dict)` (with safe defaults in `JobManifest.from_dict()` for legacy manifests).
- **Do not** generate fake `transcript/words.json` or `mix/segment-timing.json` stub files.
- Ensure `runner.py` resume logic and `studio.js` progress rendering treat `skipped_stages` as intentionally skipped (not `pending` or `failed`).

---

## 6. Codebase Audit — Every Affected File

### 6.1 New Modules
- **`app/orchestration/model_catalog.py`** *(centralized registry)* — Single source of truth for model IDs, capabilities, API surface, reference quotas, default chains, and deprecated-ID remapping.
- **`app/transcription/providers/gemini_transcribe_live.py`** — Live STT provider (only built for mode use if Phase 0 confirms acceptable behavior). Uses `client.aio.live.connect`, `ApiKeyPool`, chunking/reconnect, and cancel token.

### 6.2 Existing Files to Update

| File | Changes Required |
| --- | --- |
| [`app/domain/enums.py`](file:///home/repos/personal/luvio/app/domain/enums.py) | Add `PipelineMode(str, Enum)` (`regular`, `live_segmented`, `live_translate`). Keep `STAGE_ORDER` unchanged. |
| [`app/config.py`](file:///home/repos/personal/luvio/app/config.py) | Add `pipeline_mode` (`DUB_PIPELINE_MODE`), live STT/TTS/translate model & fallback fields; derive defaults from `model_catalog.py`. Expose non-secret fields in `SETTABLE_ENV_KEYS` / `SETTABLE_FIELDS`. |
| [`app/orchestration/quota.py`](file:///home/repos/personal/luvio/app/orchestration/quota.py) | Fix `gemini-3.1-flash-live-preview` `tpm` (`0` → `65_000`). Add job-level call/cost estimator helper and keep configured reference quotas distinct from runtime usage. |
| [`app/domain/models.py`](file:///home/repos/personal/luvio/app/domain/models.py) | Replace hardcoded model defaults (lines 138, 154, 180-182, 251-253) with `model_catalog` defaults. |
| [`app/content_classifier.py`](file:///home/repos/personal/luvio/app/content_classifier.py#L22) | **Bugfix (Phase 0):** replace `MODEL_ID = "gemini-3.1-flash-tts-preview"` with small-task text model (`"gemini-3.5-flash-lite"`). |
| [`app/voice.py`](file:///home/repos/personal/luvio/app/voice.py#L29) | **Bugfix (Phase 0, Q4):** split into `VOICE_DETECT_MODEL_ID = "gemini-3.5-flash-lite"` (audio-input gender detect) and `DEFAULT_TTS_MODEL_ID = "gemini-3.8-flash-tts"` (`VoiceProfile.model`). |
| [`app/transcription/providers/gemini_transcribe.py`](file:///home/repos/personal/luvio/app/transcription/providers/gemini_transcribe.py) | Pull primary & fallback chain from `model_catalog`. |
| [`app/translation/providers/gemini_flash.py`](file:///home/repos/personal/luvio/app/translation/providers/gemini_flash.py) | Switch primary to `gemini-helium` (pending Phase 0); explicitly pass `thinking_level` and **do not** send unsupported `thinking_budget` / `temperature` / `top_p` params if rejected by Helium. Record `model_used`. |
| [`app/translation/providers/gemini_flash_lite.py`](file:///home/repos/personal/luvio/app/translation/providers/gemini_flash_lite.py) | Pull small-task fallback chain from `model_catalog`. Add capability-gated JSON extraction fallback for Gemma 4 models (`Q3`). |
| [`app/translation/service.py`](file:///home/repos/personal/luvio/app/translation/service.py) | Source `MODEL_ID` / `REPAIR_MODEL_ID` from `model_catalog`. Record `model_used` on project/translation artifact. |
| [`app/tts/providers/gemini_flash_tts.py`](file:///home/repos/personal/luvio/app/tts/providers/gemini_flash_tts.py) | Pull batch TTS chain from `model_catalog` (primary `gemini-3.8-flash-tts`). |
| [`app/tts/providers/gemini_live.py`](file:///home/repos/personal/luvio/app/tts/providers/gemini_live.py) | Pull live TTS chain from `model_catalog` (primary `gemini-4-live`), filtered by `api_surface`. Add optional output-transcript fidelity check logging. |
| [`app/tts/service.py`](file:///home/repos/personal/luvio/app/tts/service.py) | Pull defaults from `model_catalog`. Add explicit `force_live_tts: bool = False` (with logging/telemetry) instead of silently bypassing `live_benchmark_passed` on `regular` `throughput` mode. |
| [`app/gemini.py`](file:///home/repos/personal/luvio/app/gemini.py) | Default to `gemini-4-live-translate`, fallback `gemini-3.5-live-translate-preview`. Add `speech_config` (optional preset voice vs speaker mirror), `system_instruction` (global `context`), silence-boundary chunking, per-chunk checkpoints, reconnect on drop, cancel-token checks, and drift measurement. |
| [`app/alignment/transcriber.py`](file:///home/repos/personal/luvio/app/alignment/transcriber.py) | Keep on **batch STT** (`Q2`) for accurate word-level timestamps; never pass utterance-level live STT. |
| [`app/orchestration/manifest.py`](file:///home/repos/personal/luvio/app/orchestration/manifest.py) | Update default `models` dict via `model_catalog`. Add `skipped_stages` and `mode_meta` fields with backward-compatible `from_dict`. |
| [`app/orchestration/rerun.py`](file:///home/repos/personal/luvio/app/orchestration/rerun.py) | Make `plan_rerun()` **direction-aware across all 6 mode transitions** (e.g., if `regular` and `live_segmented` share batch STT, switching between them restarts at `TTS_PARTIAL`, saving STT quota; any transition to/from `live_translate` restarts at `TRANSCRIBED` and invalidates incompatible artifacts). Verify `source/audio.wav` & Demucs stems are never mutated. |
| [`app/orchestration/runner.py`](file:///home/repos/personal/luvio/app/orchestration/runner.py) | Add `pipeline_mode` to `StudioContext` & `context_params`. Branch provider validation guard (lines 402-405) for `live_translate`. Support `skipped_stages` during resume. Remap retired model IDs when resuming old manifests. Record `live_translated_audio` artifact metadata. |
| [`app/orchestration/validator.py`](file:///home/repos/personal/luvio/app/orchestration/validator.py) | Add mode-specific artifact validation (`live_translated_audio` for `live_translate` vs `transcript/words.json` + `tts/chunk-*.wav` for segmented modes). Ensure `skipped_stages` are recognized as valid. |
| [`app/studio/application.py`](file:///home/repos/personal/luvio/app/studio/application.py) | Add `pipeline_mode` to `StudioJobRequest` (line 64), validate allowed values, thread through `start_job`, `_request_from_manifest` (line 1164), `preview_rerun`, `rerun_job`, `preview_duplicate`, `duplicate_job`, and job snapshot (line 212). Route single-segment re-translation through `repair_model`. Return `ignored_params` for inapplicable overrides. Respect `test_architecture_boundaries.py`. |
| [`app/studio/server.py`](file:///home/repos/personal/luvio/app/studio/server.py) | Accept `pipeline_mode` in `POST /api/jobs` (line 477), `GET/POST /api/config`, rerun/duplicate endpoints, and `GET /api/inspect` (returning mode-appropriate call, budget, and cost estimates). |
| [`app/cli.py`](file:///home/repos/personal/luvio/app/cli.py) | Add `--pipeline-mode {regular,live_segmented,live_translate}` (default `None` for rerun compatibility). Update model-override help strings from `model_catalog`. |
| [`app/studio/static/index.html`](file:///home/repos/personal/luvio/app/studio/static/index.html) | Add 3-option **Pipeline Mode** selector in **New Dubbing Job** modal + Re-run/Duplicate modal. Include explicit `live_translate` non-editability notice and avoid "Unlimited" wording. |
| [`app/studio/static/studio.js`](file:///home/repos/personal/luvio/app/studio/static/studio.js) | Add `syncJobFormForPipelineMode()` per Section 4 matrix. Send `pipeline_mode` on create/rerun/duplicate. Render `skipped_stages` as `skipped` (not `pending`). Disable Segment Editor cleanly with explanation for `live_translate`. |

### 6.3 Existing Tests Affected
- [`tests/unit/test_api_key_pool_fallbacks.py`](file:///home/repos/personal/luvio/tests/unit/test_api_key_pool_fallbacks.py)
- [`tests/unit/test_cli_url_ingest.py`](file:///home/repos/personal/luvio/tests/unit/test_cli_url_ingest.py)
- [`tests/unit/test_model_fallbacks.py`](file:///home/repos/personal/luvio/tests/unit/test_model_fallbacks.py)
- [`tests/unit/test_studio_application.py`](file:///home/repos/personal/luvio/tests/unit/test_studio_application.py)
- [`tests/unit/test_tts_fallback_v2.py`](file:///home/repos/personal/luvio/tests/unit/test_tts_fallback_v2.py)
- [`tests/unit/test_architecture_boundaries.py`](file:///home/repos/personal/luvio/tests/unit/test_architecture_boundaries.py) *(must remain passing)*

---

## 7. Resolved Open Questions (from Reviews)

| Question | Decision |
| --- | --- |
| **Q1: `live_translate` stage representation** | Record only executed stages in `completed_stages`; store skipped stages in `manifest.skipped_stages` + `manifest.mode_meta`. No fake stub artifacts. |
| **Q2: Alignment STT in `live_segmented`** | Keep **batch STT** (`gemini-3.5-transcribe` / `gemini-transcribe-1`) for word-level alignment. Never synthesize word timestamps from utterance-level live STT. |
| **Q3: Gemma 4 JSON schema support** | Use a capability-gated adapter: `response_json_schema` when `supports_json_schema=True` → prompt-based `extract_json` fallback → strict validation retry. |
| **Q4: `app/voice.py` & `app/content_classifier.py` model bug** | Ship early in Phase 0: split `VOICE_DETECT_MODEL_ID = "gemini-3.5-flash-lite"` and `DEFAULT_TTS_MODEL_ID = "gemini-3.8-flash-tts"`. Add guardrail test forbidding TTS-only models on text/classification paths. |
| **Q5: `live_translate` voice & context support** | Keep **both** enabled: `voice` defaults to speaker mirroring with optional preset voice via `speech_config` (applies to all speakers); global `context` passed via `system_instruction`. |

---

## 8. Phased Implementation Plan

### Phase 0 — Technical Validation & Early Bugfix Gate *(do before mode code)*
1. **Immediate bugfix:** Fix `app/content_classifier.py` and split `app/voice.py` (`Q4`) with a guardrail unit test.
2. **Real API smoke checks (small throwaway samples, separate from offline suite):**
   - `gemini-helium`: verify `thinking_level` vs `thinking_budget` / `temperature` / `top_p`; benchmark dubbing translation quality vs `gemini-4-hydrogen` and `gemini-3.8-flash`.
   - `gemini-transcribe-live-1`: confirm timestamp granularity (utterance vs word). Decide whether `live_segmented` uses live STT or stays on batch STT (`gemini-transcribe-1` vs `gemini-3.5-transcribe`).
   - `gemini-4-live`: benchmark verbatim text recitation, pronunciation, speaker consistency, and segment boundaries vs `gemini-3.8-flash-tts`.
   - `gemini-4-live-translate`: confirm `speech_config` preset voice, `system_instruction` glossary/register, synchronized transcripts, and > 10 min chunking/reconnect.
   - Check deprecation/access status of `gemini-3.1-flash-tts-preview`, `gemini-2.5-flash-preview-tts`, `gemini-3.1-flash-live-preview`, `gemini-2.5-flash-native-audio-latest`, and `gemma-4-31b-it` JSON schema support.

### Phase 1 — Centralized Model Catalog & Config
- Create `app/orchestration/model_catalog.py` with capability flags, `api_surface`, reference quotas, defaults, chains, and deprecated-ID remapping.
- Update `enums.py`, `config.py`, `quota.py` (`tpm=65_000` on `gemini-3.1-flash-live-preview`), `domain/models.py`, and provider default constants to read from `model_catalog`.
- Add catalog-drift unit test ensuring no duplicated hardcoded defaults.

### Phase 2 — Providers & Session Recovery
- Update `gemini_flash.py` (`thinking_level` support for Helium), `gemini_flash_lite.py` (capability-gated Gemma JSON fallback), `gemini_flash_tts.py`, `gemini_live.py`, and `tts/service.py` (`force_live_tts`).
- Implement `gemini_transcribe_live.py` (if Phase 0 approves live STT).
- Harden `app/gemini.py` with `speech_config`, `system_instruction`, silence-boundary chunking, per-chunk checkpoints, reconnect/resume, cancel-token checks, and drift tracking.

### Phase 3 — Orchestration, Manifest, Rerun & Validator
- Update `manifest.py` (`skipped_stages`, `mode_meta`), `rerun.py` (all 6 directed transitions), `runner.py` (mode dispatch, relaxed guard for `live_translate`, retired-ID remapping, `live_translated_audio` artifact), and `validator.py` (mode-specific validation).

### Phase 4 — Facade, Server, CLI & Web Studio UI
- Update `application.py` (`pipeline_mode`, `ignored_params`, small-task routing for single-segment edits), `server.py` (preflight estimate/cost warning in `/api/inspect`), `cli.py`, `index.html`, and `studio.js` (conditional controls, `live_translate` notice, `skipped` stage rendering, disabled Segment Editor).

### Phase 5 — Verification & Docs
- Run `pytest -m "not integration"`, `ruff check app/ tests/`, `mypy app/`.
- New test suites:
  - `tests/unit/test_model_catalog.py` (drift check, capability compatibility, retired-ID remap, no TTS-only model on text/classification callers).
  - `tests/unit/test_pipeline_modes.py` (all 3 modes with fake providers, **all 6 directed rerun/duplicate transitions**, `live_translate` skip/resume/validator, `ignored_params`, `force_live_tts` preserving `regular` `throughput` guard, error taxonomy).
  - `tests/unit/test_live_recovery.py` (> 15 min simulated chunking, WebSocket drop/reconnect without lost or duplicated audio, cancel safety, drift warning).
  - `tests/unit/test_mode_contract_drift.py` (Section 4 parameter matrix vs `StudioJobRequest`, CLI flags, and `index.html` controls).
- Optional gated integration tests (`@pytest.mark.integration`) comparing all 3 modes on the same source video (multi-speaker, BGM, silence, > 15 min).
- Update `AGENTS.md`, `README.md`, and `docs/google-ai-studio-models.md`.
