# Luvio — Video Dubbing with Gemini Live Translation

Luvio is a Python CLI tool and Web Studio that dubs MP4 videos by translating the audio to Persian using Gemini Live Translation.

## Prerequisites

- Python 3.11+
- FFmpeg installed and available in PATH
- Google API key with access to Gemini Live Translation

## Supported Platforms

- Linux
- macOS
- Windows (with Git Bash, PowerShell, or command prompt)

## Installation

1. Clone the repository
2. Install the package in editable mode: `pip install -e .`
3. Install dev dependencies: `pip install -e ".[dev]"` (this adds pytest and pytest-asyncio)
4. (Optional) Install Demucs for vocal isolation: `pip install -e ".[demucs]"`
5. Set up your Google API key (see below)

## Environment Configuration

Create a `.env` file or export the following environment variables:

```bash
export GOOGLE_API_KEY="your_google_api_key_here"
export DUB_MAX_DURATION=1800
export DUB_CHUNK_MS=100
export DUB_OUTPUT_AUDIO_BITRATE=128k
export DUB_LOG_LEVEL=INFO
export DUB_GEMINI_MODEL=gemini-3.5-live-translate-preview
export DUB_TARGET_LANGUAGE=fa
export DUB_BED_DB=-28.0
export DUB_DIALOGUE_DB=4.0
# export DUB_GEMINI_DEBUG=1  # opt-in live-session transcript logging
```

## Usage

Luvio can be run via the command line or through the local Web Studio UI.

### Web Studio UI

Launch the local web interface to create, monitor, review, and manage dubbing jobs in your browser:

```bash
# Via the main CLI (opens http://127.0.0.1:8765 automatically)
python dub.py --studio

# Or run the Studio server module directly
python -m app.studio

# Custom port, job directory, and headless mode (no auto-open)
python -m app.studio --port 9000 --job-dir .dub --no-browser
```

From the Web Studio UI you can:
- **Start jobs** from a local video file path or a remote URL (with pre-flight media probe and TTS quota estimates).
- **Monitor progress** live across all pipeline stages with pause, resume, and cancel controls.
- **Review and edit segments** (update translation text, regenerate TTS chunks, or apply alignment overrides).
- **Re-run or duplicate jobs** with updated parameters (previewing which cached stages will be reused before running) and delete jobs with confirmation.
- **Configure settings** (non-secret options persisted to `.env`; API keys are never exposed in the UI).

### Command-line reference (all flags)

```bash
python dub.py --input video.mp4 --output dubbed.mp4 [options]
```

**Required:**
- `--input` / `-i` — input MP4 path
- `--output` / `-o` — output MP4 path

**Web Studio UI:**
- `--studio` — launch the local Web Studio UI server on `http://127.0.0.1:8765`
- `--port <port>` — port for Web Studio server (default: `8765`)
- `--no-browser` — do not open browser automatically

**Job control:**
- `--job-dir <dir>` — durable job directory (default: `<output>.job`)
- `--resume` — resume from last completed stage using cached artifacts
- `--force-stage <STAGE>` — re-run from stage (e.g., `TRANSLATED`, `TTS_PARTIAL`, `MIXED`)

**Language & context:**
- `--source-lang <lang>` — source language override (default: `en`)
- `--target-lang <lang>` — target language override (default: `fa`)
- `--context <genre>` — `auto`, `course`, `comedy`, `tech`, `documentary`, `story`, `vlog`

**Voice & TTS:**
- `--voice <id>` — voice profile (default: `fa-narrator-01`); options include `male`, `female`, `puck`, `charon`, `fenrir`, `kore`, `aoede`
- `--gender <auto|male|female>` — force speaker gender (default: `auto`)
- `--tts-strategy <quality|balanced|throughput>` — quota routing (default: `balanced`)

**Audio processing:**
- `--bed-db <dB>` — background bed attenuation (default: `-28.0`)
- `--dialogue-db <dB>` — dubbed dialogue volume boost (default: `4.0`)
- `--vocal-removal <auto|demucs|none>` — vocal isolation (default: `auto`, requires `pip install -e ".[demucs]"`)
- `--mute-speech` — mute original audio under speech windows (instead of ducking)

**Model overrides:**
- `--translation-model <model>` — override translation model
- `--transcribe-model <model>` — override transcription model
- `--tts-model <model>` — override TTS model
- `--repair-model <model>` — override repair model

**API keys:**
- `--api-key <key>` or `--api-keys <key1,key2>` — override `.env` keys

**Example invocations:**
```bash
# Studio dubbing with male voice
python dub.py --input video.mp4 --output dubbed.mp4 --gender male --context tech

# Resume interrupted job
python dub.py --input video.mp4 --output dubbed.mp4 --resume
```

Notes:
- The dubbing pipeline runs a segmented pipeline (STT → translate → TTS → align → time → mix → mux).
- By default the background bed is the attenuated original mix (`--bed-db`, default `-28.0`). Neural vocal stem separation is supported via Demucs (`--vocal-removal demucs` or `--vocal-removal auto`; requires `pip install -e ".[demucs]"`).
- The job dir holds `manifest.json` + `project.json` + `segment-timing.json` + `tts/` + `dialogue.wav`/`mixed.wav`; re-running with `--resume` resumes from the last completed stage (stages reuse cached artifacts on disk).

## Expected Output

The tool will create an MP4 file with:
- Original video stream (copied, not re-encoded)
- Persian audio track (translated from original audio)

Progress will be displayed as:
```
[1/5] Validating input...
[2/5] Probing media...
[3/5] Translating with Gemini...
[4/5] Finalizing Persian audio...
[5/5] Muxing video...
Done.
```

## Limitations

- Maximum duration: 30 minutes
- One-speaker assumption
- English to Persian only
- No perfect synchronization guarantee
- No voice cloning
- Resuming interrupted jobs via `--resume` is supported using cached artifacts in the job directory

## Error Behavior

The application uses the following exit codes:

- `0`: SUCCESS
- `2`: CLI_USAGE_ERROR
- `10`: CONFIG_ERROR
- `20`: INPUT_ERROR
- `30`: FFMPEG_ERROR
- `40`: GEMINI_ERROR
- `50`: OUTPUT_ERROR
- `60`: INTERNAL_ERROR
