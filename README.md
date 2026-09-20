# Video Dubbing with Gemini Live Translation

A Python CLI tool that dubs MP4 videos by translating the audio to Persian using Gemini Live Translation.

## Prerequisites

- Python 3.8+
- FFmpeg installed and available in PATH
- Google API key with access to Gemini Live Translation

## Supported Platforms

- Linux
- macOS
- Windows (with Git Bash or similar POSIX environment)

## Installation

1. Clone the repository
2. Install dependencies: `pip install -r requirements.txt`
3. Set up your Google API key (see below)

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
# export DUB_GEMINI_DEBUG=1  # opt-in live-session transcript logging
```

## Usage

```bash
# Fast path (legacy): continuous Live stream + one global stretch
python dub.py --input input.mp4 --output output.mp4
python dub.py --input input.mp4 --output output.mp4 --mode fast
```

### Segment mode (per-segment timing + background bed + resume)

```bash
python dub.py --input input.mp4 --output output.mp4 --mode segment \
  --segments segments.json --job-dir output.job [--bed-db -20]
```

`segments.json` (`{"segments": [...]}` or a bare list):

```json
{"segments": [
  {"id": "s1", "source_start": 0.0, "source_end": 2.4,
   "speaker_id": "spk1", "source_text": "hello",
   "translated_text": "سلام"},
  {"id": "s2", "source_start": 2.4, "source_end": 5.0,
   "source_text": "goodbye", "translated_text": "خداحافظ"}
]}
```

Notes:

- v1 requires `translated_text` up front (text-MT provider is a
  `SegmentTranslator` slot, not yet wired to a live API).
- `--tts tone` is a deterministic dev stand-in (sine tone fitted to each
  window), useful for validating timing/mix/resume — not shippable speech.
  A real voice implements `SegmentTTS.synthesize()` in
  `app/segment_pipeline.py`.
- The background bed is the attenuated original mix (`--bed-db`, default
  −20 dB). True dialogue/background stem separation is future work.
- The job dir holds `manifest.json` + `project.json` + `timing.json` +
  `tts/` + `dialogue.wav`/`mixed.wav`; re-running resumes completed stages
  (stage = complete only if its artifact exists on disk).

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
- No resume after session loss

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
