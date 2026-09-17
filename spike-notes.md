# Spike Notes: Gemini Live Translation

## Date
2024 - Implementation Step 001

## Objective
Prove whether a Gemini Live Translation session can receive 16 kHz mono signed 16-bit little-endian PCM chunks and return Persian audio PCM.

## SDK Information
- **Package**: `google-genai`
- **Installed Version**: 2.24.0

## Observations

### SDK API Shape
The `google-genai` SDK (v2.24.0) provides:
- `genai.Client` for API access
- `LiveConnectConfig` for configuring live sessions
- Async context manager support via `client.aio.live.connect()`

### Expected Audio Format
**Input:**
- Sample rate: 16000 Hz
- Channels: 1 (mono)
- Sample width: 2 bytes (16-bit signed)
- Endianness: Little-endian

**Output:**
- Sample rate: 24000 Hz (as per requirements)
- Channels: 1 (mono)
- Sample width: 2 bytes (16-bit)

### Chunk Calculation
Formula: `chunk_bytes = sample_rate * channels * sample_width * chunk_ms // 1000`

For 16kHz mono 16-bit at 100ms:
- `16000 * 1 * 2 * 100 // 1000 = 3200 bytes`

### Exit Codes
| Code | Meaning |
|------|---------|
| 0    | Success |
| 10   | Configuration error (missing API key) |
| 20   | Input fixture error |
| 40   | Gemini/API error |
| 60   | Internal error |

## Blockers

### BLOCKED BY EXTERNAL DEPENDENCY

The spike could not be fully executed due to missing external dependencies:

1. **GOOGLE_API_KEY**: Not set in environment
   - Required for authenticating with Google AI API
   - Must be obtained from Google AI Studio or Cloud Console

2. **Real English Audio Fixture**: 
   - A test fixture was generated (`fixtures/test_input.wav`) containing a 440Hz sine wave
   - This is sufficient for format testing but not for translation quality testing
   - Real speech audio needed for meaningful translation tests

3. **Network Access to Gemini**:
   - Cannot verify without valid API key
   - Live translation endpoint: `gemini-2.5-flash-preview-tts`

## Command Attempted
```bash
python scripts/spike_live_translate.py \
  --input fixtures/test_input.wav \
  --output-pcm output_persian.pcm \
  --output-wav output_persian.wav
```

## Actual Output
```
[ERROR] GOOGLE_API_KEY environment variable is not set
[ERROR] Configuration error: API key required
```

## Remediation Attempts
1. Verified `google-genai` SDK is installed (v2.24.0)
2. Created test WAV fixture with correct format (16kHz, mono, 16-bit)
3. Implemented proper exit code handling for configuration errors
4. Confirmed script help works correctly

## What Is Needed To Continue
1. Set `GOOGLE_API_KEY` environment variable with a valid Google AI API key
2. Provide real English speech audio file (WAV, 16kHz, mono, 16-bit)
3. Ensure network connectivity to Google AI API endpoints

## Files Created
- `scripts/spike_live_translate.py` - Main spike script
- `scripts/generate_test_media.py` - Test media generator
- `tests/spike/test_spike.py` - Unit tests for helper functions
- `fixtures/test_input.wav` - Generated test fixture (sine wave)

## Next Steps
1. Obtain valid `GOOGLE_API_KEY`
2. Run spike with real API key and audio fixture
3. Record actual bytes sent/received
4. Verify output audio quality
5. Document any API limitations observed during live session
