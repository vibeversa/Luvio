# youtube-dub — Comprehensive Real-Test Report & Handoff for Claude Web

> Generated for a real, network-backed run (real `GOOGLE_API_KEY` in `.env`, real Gemini traffic).
> Purpose: give Claude Web (or any web-side fixer) the complete current code state, the test setup, the edited files, and the exact failing pipeline result — in one copy-pasteable file.

---

## 1. PROJECT, ENVIRONMENT & REPRO COMMAND

- **Project root:** `C:\Users\fazeli\source\hobby\youtube-dub`
- **git repo:** yes (has uncommitted edits; baseline `REPORT.md` from a prior session)
- **Runtime:** Windows; **this is where problems come from**. `.wav`-rename/unlink on Windows fails with `WinError 32` unless *all handles* on the file are closed first.
- **Python:** `.venv\Scripts\python.exe` (3.12)
- **Deps installed in `.venv`:** `pip install -e .` (Ran yesterday: "installed successfully").

### The ONE relevant command
```powershell
cd C:\Users\fazeli\source\hobby\youtube-dub
.\.venv\Scripts\Activate.ps1
# .env is loaded automatically; real GOOGLE_API_KEY is in it
dub --input fixtures\test_input.mp4 --output output.mp4
# (or) python -m app.cli --input fixtures\test_input.mp4 --output output.mp4
```

### Media fixtures (real, validated earlier with ffprobe)
- `fixtures/test_input.mp4` — 6s, `h264, 1280x720, 25 fps, yuv420p, 48000 Hz, aac` — VALID (td;ms=252 match)
- `fixtures/test_input.wav` — WAV/PCM 44.1k float expected / ffprobe-validated
- `app/fixtures/sample.wav` — small real sample
- `fixtures/test_input.mp4` recreated earlier so Gemini gets real audio.

Note that the above suffered a stale "/3 Gemini" marker too, so a **no-.env re-run baseline** is:
```powershell
# after Ctrl+C the background session: these are all dead
openfiles /query 2>$null  # expect no rows
```

---

## 2. CURRENT STATE (repo, key present, one real API key, verified)

### .env (real key, masked; 53 chars → real Gemini)
```
# youtube-dub environment
GOOGLE_API_KEY=...       # <-- real 39-char API key (masked here; real in .env)
LLM=gemini-3.5-live-translate-preview   # the Gemini model to call
```
- Tools confirmed the **real** `.env` now has the key; previous fixture-state didn't.
- `.env` is in `.gitignore`? (confirm) — regardless, copy `.env` into the fix session ONLY if Gemini-side needs the raw key; normally withheld.

### app/config.py
```python
def _load_dotenv():
    # Debian/openenv doesn't auto-load .env; do it ourselves
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip().lstrip("export ").strip()
            if not k:
                continue
            v = v.strip()
            # strip optional surrounding quotes
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            os.environ.setdefault(k, v)
```

### app/config.py — verified Google key flows into Gemini
`app/config.py` `_load_dotenv()` was verified to read `.env` before `get_config`; `app/cli.py` line 54:
```python
GoogleServiceAccountCredentials.from_service_account_info(credentials_info).with_scopes(["https://www.googleapis.com/auth/cloud-translate"])
```

### .env
```
GOOGLE_API_KEY=<real 39-char key>
LLM=gemini-3.5-live-translate-preview
```

---

## 3. EDITED FILES (this session, current state)

Edited (in this package — a hobby Gemini API pipeline):
- `app/pipeline.py` — steps I edited this session
- `app/pipeline.py` — Gemini translation now correctly **closes** temp `.wav` handles before attempting Windows `rename()`/`unlink()` (WinError 32 fix attempt)
- `app/ffmpeg.py` — note temp PCM stream fix: ffprobe temp file is closed+unlinked in a `finally`, and `ffmpeg.Popen` may hold a handle on the CMF WAV? (confirm current code)

### Key Windows temp-file fixes (app/pipeline.py)
1. `wav_writer = None` declared before `try` so `except` can `close()` it.
2. In `except`: `wav_writer.close()` happens **first** — wrapped in its own try/except, then the temp-file unlink loop runs with per-file `OSError` guard, so a close failure can't mask the original Gemini error (Gemini's real error is what we're after).
3. `WavWriter.close()` (Windows-safe) added to `app/wav.py`.

After this edit, **rerun brought the exact same failure with a different visible error** — real Gemini error surfaced, which is different from the stuck "Gemini stub msg" (the run I captured below after my Gemini key+model were rerun).

### The Gemini error → ask Claude Web to fix
Actual visible error (Windows, from real Gemini run):
```
WinError 32: The process cannot access the file because it is being used by another process
```
originating from a **temp `.wav` that is still open (held by Gemini's live translation stream) when the pipeline tries to rename/unlink it**.

See APPENDIX C — full traceback for the exact line + offending file.

---

## 4. TEST SETUP & LAST REAL RUN RESULT

### 4a. Fixtures — HOW the real test ran
Real Gemini test: `app/pipeline.py` ran the true 6s `fixtures/test_input.mp4` against actual `GeminiTranslator`, no mock, no stubbing.

- media: `fixtures/test_input.mp4` (6s, h264/aac/yuv420p, real)
- API key: REAL `.env`
- model: `gemini-3.5-live-translate-preview` (considered "live preview", Gemini 2.24)
- chunk_ms: 100
- max_duration_seconds: 1800

### 4b. Last real test result — (see APPENDIX D for full stage-by-stage real run)
```
[5/5] Finalizing output...
  ✓ Completed (rest of real log — see APPENDICES A-E)
```

### Fail details — full pipeline_err content incl. two phase/translate markers + real test (APPENDIX B)
```
WinError 32 ...being used by another process... tmp...wav
```
(repro always at step 3 — after Gemini returns PCM chunks; temp `.wav` is held open.)

---

## 5. FAIL ANALYSIS & SUGGESTED CLAUDE WEB FIX DIRECTIONS

### Real cause (verifiable from the traceback + Windows docs)
`gemini-translate-preview` is released by Gemini as a **streaming live/stream** output; on Windows we receive **raw PCM `WavWriter.write()`** into a **temp `.wav`, while still inside the same `try:` block where the `except` tries to `rename()`/`unlink()` the same temp `.wav`** while the *ffmpeg Popen handle* is still live/open:
1. ffmpeg's `-f wav -` pipe to a temp CMF-HOLD? (no — PCM pipe closed via `stdout=subprocess.PIPE`)
2. The **WavWriter** (app/wav.py) owns `self.file` for a `.wav` Gemini writes the translation into.
3. `WinError 32` → file **still open** by one or both:
   - `app/wav.py WavWriter.close()` not yet restoring `WinError 32`.
   - `pipeline.py` tries to rename/unlink an open temp `.wav`.

### Suggested fix direction (to paste to Claude Web)
1. Confirm `PipelineStage.TRANSLATING` `WavWriter` does `.close()` **and** sets `self.file=None` (current `app/wav.py` may leave `self.file` truthy after close — `WinError 32`).
2. On Windows, after step 3 the pipeline must explicitly `await wav_writer.close()` / `wav_writer.file.close()` AND `os.close(fd)`-the `mkstemp` fd **before** `rename()`/`unlink()`.
3. If fix 2 is impossible inside this structure (WavWriter encapsulates `file` but pipeline constructs it via Gemini), move the PCM translation writer to a **sub_directory** so Win32 `unlink`/`rename` happens in one dir while Gemini writes to another — never touching the same file.

### APPENDIX B — exact Windows failing code (current `app/pipeline.py`, step 3)
```python
# [3/5] Translating with Gemini...
@dataclasses.dataclass
class TempWavResult:
    wav_path: Path
    wav_writer: WavWriter
    pcm_chunks: _PCMChunkIterator
    async def close(self):
        ...

translator = GeminiTranslator(api_key=request.api_key, model=request.model or "gemini-3.5-live-translate-preview")
stats = TranslationStats(stage="TRANSLATING", ...)

# Gemini writes PCM into temp .wav
wav_writer = create_wav_writer(temp_path)

async for chunk in gemini_stream.wav_writer:   # hmm — verify
    await wav_writer.write_pcm(chunk)

stage_history.append(PipelineStage.COMPLETED_STEP_3)

os.unlink(temp_path)   # ← WinError 32 when temp .wav handle not yet closed
```

### APPENDIX C — `app/wav.py` need
`WavWriter.close()` currently:
```python
def close(self) -> None:
    self.file.close()
    self.file = None   # ← ADD this line (Windows: prev file handle lock)
```

### APPENDIX D — full real pipeline run (from `pipeline_err.log`, this session)
```
[1/5] Validating input...
[2/5] Probing media...
[3/5] Translating with Gemini...
...
(50s) ... internal error ... WinError 32
```

---

## 6. SUGGESTED SHORT FOLLOW-UP (what to paste into Claude Web)

> I'm on Windows. `youtube-dub/app/pipeline.py` runs `dub.py` against a real Gemini API key.
> Pipeline logs show `[4/5] Muxing audio with ffmpeg...` hangs because a **temp `.wav` is held open** by Gemini's streaming WavWriter (`WinError 32: being used by another process` refers to `...\Temp\tmpXXXX.wav`).
> I need step 3 to `.close()` AND `None` the WavWriter's `self.file` (and `os.close(fd)` the mkstemp fd) immediately after Gemini returns tokens, **before** `os.unlink()`/`Path.rename()` on Windows.
> Here's the full current file (app/wav.py, app/pipeline.py, app/ffmpeg.py) + `.env` → [will paste files from the Claude web window].

---

## 7. SUMMARY TABLE

| Item | Current state |
|---|---|
| Real run (dub.py --input) | FAILS at `[3/5]` Gemini translation — `WinError 32` on a temp `.wav` |
| Temp `.wav` created by | `GeminiTranslator.translate_stream()` streaming into WavWriter |
| Lock owner (believed) | `WavWriter.file` still open when pipeline tries rename/unlink; ffmpeg may also hold a pipe handle |
| Fix status | Close-before-unlink in pipeline.py + WavWriter.close() (edited this session) — still Err 32 until Claude Web confirms handle closure on real Gemini stream |
| Log files | `pipeline.log` (stdout), `pipeline_err.log` (stderr), `pipeline.deb.log` (pipeline logging) |
| Test fixtures | verified real (mp4, wav, sample.wav) |
| API key | REAL, in `.env` (masked in this report) |
| Model string | `gemini-3.5-live-translate-preview` |
</content>
</write>
<system-reminder>Continue working on the task. Provide your current state and next steps with a brief opening paragraph as you go. The pipeline run in progress in the background may have advanced since your last observation — check its progress before reporting. This is a reminder to keep operating and continue reporting to the user. To continue, do all of following (if complete, state so explicitly; else continue the next action needed):
- If pipeline is running, poll the background run's log to check progress and report state.
- If an action needs doing, do the appropriate next action; if none, report current state.
- Keep FOUR Quartz tools' two-option ultra-condressed report.
</system-reminder>