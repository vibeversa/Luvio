Here is the full plan translated into English, preserving all code blocks, tables, and structure exactly as requested.

# youtube-dub V2

## Segmented Batch Dubbing Architecture & Implementation Plan

### Version Goal

Version 2 must transition from a linear pipeline:

```text
Audio Stream
→ Live Translation
→ One Large WAV
→ Global atempo
→ MP4
```

to a segmented architecture:

```text
Video
→ Source STT
→ Timestamped Dubbing Script
→ Whole-Script Translation
→ Batched TTS
→ Target-Audio Alignment
→ Segment Timing
→ Audio Mix
→ Final Video
```

The current version uses a linear pipeline with Live Translation, WAV, and global synchronization; the initial specification explicitly defined synchronization, translation, TTS, mixing, caching, and pipeline state as core concerns.

# 1. Key Principle of V2

## API Requests Should Map to Stages, Not Segments

We must avoid this pattern:

```text
segment 1 → API
segment 2 → API
segment 3 → API
...
segment 200 → API
```

Instead, use:

```text
SOURCE AUDIO
    ↓
1 STT request
    ↓
ENTIRE TRANSCRIPT
    ↓
1 TRANSLATION request
    ↓
ENTIRE DUBBING SCRIPT
    ↓
N TTS requests
    ↓
FINAL DUBBED AUDIO
```

Goal:

```text
1 × STT
1 × Translation
~4–8 × TTS
1 × Target Alignment STT
```

For a typical video, without retries:

```text
~7–11 API calls
```

Not hundreds of calls.

---

# 2. Model Stack

## Primary Stack

| Stage                   | Model                          | Strategy                         |
| ----------------------- | ------------------------------ | -------------------------------- |
| Source STT              | `gemini-3.5-transcribe`        | 1 request / ≤30 min              |
| Translation             | `gemini-3.8-flash`             | ideally 1 request / entire video |
| TTS                     | `gemini-3.1-flash-tts-preview` | large chunks                     |
| Target alignment        | `gemini-3.5-transcribe`        | 1 request / ≤30 min              |
| Emergency repair        | `gemini-3.5-flash-lite`        | only when needed                 |
| Long-video TTS overflow | `gemini-3.8-live`              | fallback                         |

`Gemini 3.5 Transcribe` officially supports Farsi (`fa-IR`), speaker diarization, word-level timestamps, and up to 30 minutes per file when timestamps/diarization are enabled.

`Gemini 3.8 Flash` currently has a 1M-token input context and 64K output-token limit, and supports structured output, making it well suited to a whole-script translation request.

`Gemini 3.1 Flash TTS` supports single- and multi-speaker speech, but Google recommends splitting long outputs because quality/consistency can drift after a few minutes.

---

# 3. Quota Strategy

The application must become **quota-aware**.

Do not hardcode:

```text
10 TTS calls
```

into the pipeline.

Instead define:

```python
ModelQuota(
    model="gemini-3.1-flash-tts-preview",
    rpm=3,
    rpd=10,
)
```

and:

```python
QuotaBudget(
    daily_limit=10,
    reserved_for_retry=2,
    planned_budget=8,
)
```

The supplied account data shows:

```text
Gemini 3.8 Flash
5 RPM
250K TPM
20 RPD

Gemini 3.5 Flash-Lite
15 RPM
250K TPM
500 RPD

Gemini 3.5 Transcribe
3 RPM
10K TPM
25 RPD

Gemini 3.1 Flash TTS
3 RPM
10K TPM
10 RPD
```

The application should reserve part of the quota for retries.

For example:

```text
TTS daily limit = 10

8 planned calls
+
2 retry/reserve calls
```

Never intentionally consume all 10 during normal processing.

---

# 4. Stage 1 — Media Preparation

Keep FFmpeg as the local media engine.

```text
Input MP4
   ↓
FFprobe
   ↓
Validate
   ↓
Extract source audio
```

Preferred artifact:

```text
source/audio.wav
```

Use a clean format suitable for transcription.

Do not send 100 ms PCM chunks to the transcription model.

Instead:

```text
complete audio file
→ Files API upload
→ one transcription request
```

Google explicitly recommends uploading longer audio files through the Files API before transcription.

---

# 5. Stage 2 — Source Transcription

## Model

```text
Gemini 3.5 Transcribe
```

Configuration:

```text
mode:
    verbatim

language:
    automatic or known source language

diarization:
    enabled

word timestamps:
    enabled
```

This produces the source timeline.

Example:

```json
{
  "words": [
    {
      "word": "Today",
      "start_ms": 12420,
      "end_ms": 12880,
      "speaker": "spk_1"
    },
    {
      "word": "we",
      "start_ms": 12900,
      "end_ms": 13060,
      "speaker": "spk_1"
    }
  ]
}
```

The API supports combining speaker diarization and word timestamps.

---

# 6. Important: Do NOT use the model's raw word list directly as dubbing segments

Create a local segmentation stage.

```text
Word timestamps
       ↓
Local segment builder
       ↓
Dubbing segments
```

Rules:

```text
speaker change
        → hard boundary

sentence end
        → preferred boundary

silence > configurable threshold
        → boundary

long segment
        → split

very short segment
        → merge with neighbor
```

Target:

```text
~2–8 seconds per dubbing segment
```

not necessarily exactly one sentence.

Example:

```json
{
  "id": "S0042",
  "start_ms": 12420,
  "end_ms": 15170,
  "speaker": "spk_1",
  "text": "Today we're going to talk about..."
}
```

This segmentation requires no additional AI request.

---

# 7. Stage 3 — Build the Complete Dubbing Script

Now create one canonical document.

Example:

```json
{
  "project": {
    "source_language": "en",
    "target_language": "fa"
  },
  "segments": [
    {
      "id": "S0001",
      "start_ms": 12420,
      "end_ms": 15170,
      "duration_ms": 2750,
      "speaker": "spk_1",
      "text": "Today we're going to talk about..."
    },
    {
      "id": "S0002",
      "start_ms": 15520,
      "end_ms": 18400,
      "duration_ms": 2880,
      "speaker": "spk_1",
      "text": "The first thing you need to understand is..."
    }
  ]
}
```

This becomes the central IR.

---

# 8. Stage 4 — Whole-Script Translation

## Model

```text
Gemini 3.8 Flash
```

## Normal operation

Send **the entire script in one request**.

This is exactly where the 1M-token context and 64K output limit are valuable.

Do not translate segments independently.

The model needs the entire script because it can then maintain:

```text
terminology
names
tone
speaker relationships
technical vocabulary
context
references to earlier statements
```

---

# 9. Translation Request Format

Use structured JSON rather than free-form prose.

Input:

```json
{
  "task": "create_dubbing_script",
  "source_language": "en",
  "target_language": "fa-IR",

  "rules": {
    "preserve_segment_ids": true,
    "preserve_timestamps": true,
    "one_to_one_segments": true,
    "natural_spoken_language": true,
    "do_not_add_information": true,
    "preserve_names_and_numbers": true,
    "optimize_for_voice_delivery": true
  },

  "segments": [
    {
      "id": "S0001",
      "start_ms": 12420,
      "end_ms": 15170,
      "speaker": "spk_1",
      "source": "Today we're going to talk about..."
    }
  ]
}
```

---

# 10. Translation Output

The model returns:

```json
{
  "segments": [
    {
      "id": "S0001",
      "start_ms": 12420,
      "end_ms": 15170,
      "speaker": "spk_1",

      "target": "امروز می‌خوایم درباره‌ی ... صحبت کنیم.",

      "duration_target_ms": 2650,

      "pronunciation": [],

      "flags": []
    }
  ]
}
```

Important:

```text
ID       → immutable
start   → immutable
end     → immutable
speaker → immutable
target  → generated
duration_target → advisory
```

The model is **not allowed to change the timeline**.

---

# 11. Why duration should be part of translation

This is the central quality improvement.

The model sees:

```text
source duration = 2750ms
```

and therefore knows:

```text
Do not produce an unnecessarily long Persian sentence.
```

Prompt:

```text
Translate naturally for spoken Persian.

The translated sentence must preserve the meaning,
but should be reasonably speakable within the provided
source time window.

Prefer natural spoken Persian over literal translation.
Do not omit important information merely to shorten it.
```

The output:

```text
target
+
duration estimate
```

is then passed to TTS.

The duration estimate is **not authoritative**.

Actual TTS timing comes later.

---

# 12. Do not add a separate Translation QA call by default

Instead make the main 3.8 Flash request perform:

```text
translation
+
consistency checking
+
terminology consistency
+
dub suitability review
```

and return:

```json
{
  "global_quality": "good",

  "flags": [
    {
      "segment_id": "S0042",
      "type": "proper_noun",
      "severity": "low"
    }
  ]
}
```

This keeps the normal path at:

```text
1 translation request
```

rather than:

```text
translation
+
QA
```

---

# 13. Flash-Lite as an Exception Path

`Gemini 3.5 Flash-Lite` has the highest RPD among the relevant text models in the supplied quota table:

```text
15 RPM
250K TPM
500 RPD
```

Do not make it part of the normal translation path.

Use it when:

```text
3.8 Flash reports suspicious segments
```

Then send all suspicious segments in **one repair request**.

Example:

```text
12 problematic segments
       ↓
one Flash-Lite request
       ↓
12 corrected segments
```

That preserves the low-call architecture.

---

# 14. Stage 5 — TTS Chunk Planner

This is the most important quota-aware component.

Do NOT do:

```text
1 segment = 1 TTS request
```

Instead:

```text
200 segments
    ↓
TTS Chunk Planner
    ↓
8 chunks
```

Each chunk contains several minutes of translated speech.

Google explicitly recommends splitting longer TTS generations because quality/consistency can drift after a few minutes.

---

# 15. Recommended TTS Chunk Size

Initial target:

```text
150–180 seconds
```

with:

```text
soft maximum ≈ 180 seconds
```

This is intentionally conservative because `Gemini 3.1 Flash TTS` has a 32K token context and Google recommends smaller chunks for longer outputs.

Example:

```text
20-minute video

0:00–2:30   → TTS 01
2:30–5:00   → TTS 02
5:00–7:30   → TTS 03
...
17:30–20:00 → TTS 08
```

That is:

```text
8 TTS requests
```

leaving:

```text
2 calls
```

from the daily 10-call quota as retry reserve.

---

# 16. TTS Chunk Boundaries

Do not blindly cut every 150 seconds.

Prefer:

```text
speaker boundary
sentence boundary
paragraph/topic boundary
```

Example:

```text
target = 150 sec

candidate boundary:
148.7 sec → good

candidate boundary:
151.4 sec → also good

candidate boundary:
154.8 sec but mid-sentence → move boundary
```

The chunk planner should optimize:

```text
chunk_duration
+
speaker continuity
+
sentence completeness
```

---

# 17. TTS Input

Each TTS request gets:

```text
Audio Profile
+
Scene
+
Director Notes
+
ordered translated segments
```

Example conceptually:

```text
AUDIO PROFILE:
Natural Iranian Persian male narrator, 30–40.

SCENE:
Technical YouTube explanation.

DIRECTOR NOTES:
Conversational.
Clear.
Confident.
Natural Iranian Persian pronunciation.
Do not sound like a news reader.
Maintain consistent speaker identity.

IMPORTANT:
Speak the supplied utterances exactly.
Do not read segment IDs, timestamps, or metadata.
Maintain the order.
Leave natural short pauses between utterances.

UTTERANCES:

[1]
امروز می‌خواهیم درباره...

[2]
اما قبل از آن باید...

[3]
نکته‌ی مهم اینجاست که...
```

The TTS prompt should be generated programmatically.

The TTS model supports steerable prompts and expressive audio tags, and supports multi-speaker generation.

---

# 18. Stage 6 — Target Audio Alignment

This is the major synchronization trick for V2.

After TTS:

```text
TTS Chunk 01
TTS Chunk 02
TTS Chunk 03
...
```

concatenate them into a target speech artifact.

Then perform:

```text
Generated Persian Audio
        ↓
Gemini 3.5 Transcribe
        ↓
word timestamps
        ↓
text alignment
```

This costs only **one additional STT request for a video up to 30 minutes**.

The model supports Farsi, word timestamps and the required audio duration for this use case.

---

# 19. Why the Second STT Is Valuable

TTS does not have to tell us:

```text
Segment 17 starts at 00:41.27
```

We recover it.

Suppose TTS generated:

```text
امروز می‌خواهیم...
```

and target transcription says:

```text
00:41.21 → امروز
00:41.48 → می‌خواهیم
...
```

The application knows that this text belongs to:

```text
S0017
```

Therefore:

```text
actual_tts_start
actual_tts_end
```

can be calculated.

---

# 20. Text Alignment Should Be Local, Not AI-Based

After target STT:

```text
known translated text
        +
actual transcribed text
        ↓
local sequence alignment
```

Use:

```text
normalized token matching
+
Levenshtein / sequence matching
+
monotonic alignment
```

No additional LLM call.

The algorithm should map:

```text
translated segment
        ↓
range of target transcript words
        ↓
audio start/end
```

This gives:

```python
SegmentAudioTiming(
    segment_id="S0042",
    start_ms=181230,
    end_ms=183840,
    confidence=0.96,
)
```

---

# 21. Resulting Audio Architecture

The system can now split the generated TTS chunks into individual segment audio:

```text
TTS chunk
    ↓
target STT timestamps
    ↓
text alignment
    ↓
segment boundaries
    ↓
segment WAV files
```

Example:

```text
tts/chunk-03.wav

       ↓

tts/segments/
    S0042.wav
    S0043.wav
    S0044.wav
    S0045.wav
```

Now synchronization becomes a normal deterministic media-processing problem.

---

# 22. Stage 7 — Segment Timing Planner

For every segment:

```text
source_start
source_end
source_duration

target_audio_start
target_audio_end
target_audio_duration
```

Calculate:

```text
duration_error
```

Then:

### Case A — Fits

```text
target audio = 2.7 sec
source slot = 2.8 sec

→ place + pad
```

### Case B — Slightly too long

```text
target = 2.95
slot   = 2.80

→ small local atempo correction
```

### Case C — Much too long

```text
target = 3.8
slot   = 2.8

→ do not aggressively stretch

→ mark for translation rewrite
```

This is important.

The system should never solve:

```text
3.8 sec → 2.8 sec
```

with extreme compression.

---

# 23. Timing Quality Rules

Initial thresholds:

```text
<= 5% deviation
    → accept

5–10%
    → gentle local adjustment

10–20%
    → consider local rewrite

>20%
    → regenerate segment/chunk
```

These thresholds should be configurable and later tuned using real samples.

---

# 24. Timing Rewrite Strategy

Suppose:

```text
Source duration = 3.0 sec

Translation:
"این موضوع چیزی نیست که من انتظارش را داشتم."

TTS:
4.2 sec
```

Do not globally slow the video.

Instead send that segment to:

```text
Gemini 3.8 Flash-Lite
```

in an exception batch:

```text
Original
Translated
Target duration
```

request:

```text
Produce a natural spoken Persian alternative
with the same meaning that can be delivered
comfortably in approximately 3 seconds.
```

All problematic segments from the same video go in one request.

---

# 25. TTS Retry Policy

Do not retry one sentence immediately with an API request.

Retry the **smallest useful TTS chunk**.

Example:

```text
Chunk 05
contains S087–S112

S097 has poor alignment
```

Regenerate:

```text
Chunk 05
```

not:

```text
entire video
```

If repeated failures occur:

```text
split Chunk 05 into:
05A
05B
```

This is the fallback strategy.

---

# 26. Long Videos

The application must have a quota-aware duration planner.

## Example: 10-minute video

```text
STT                 1
Translation         1
TTS                 4
Alignment STT       1
--------------------------------
Total               7
```

## 20-minute video

```text
STT                 1
Translation         1
TTS                 8
Alignment STT       1
--------------------------------
Total              11
```

TTS remains within the 10-RPD quota only if we reserve no retry calls, so the planner should either:

```text
use ~8 TTS calls
+
keep 2 reserved
```

and therefore target slightly larger chunks where acceptable.

This is why the chunk planner should be adaptive rather than hardcoded.

---

# 27. TTS Overflow for Longer Videos

The supplied quota makes `Gemini 3.1 Flash TTS` the primary quality path but also the obvious bottleneck.

Your table gives it:

```text
10 RPD
```

while `Gemini 3.8 Live` shows unlimited RPD.
Current Gemini 3.8 Live accepts text input and audio output, and audio-only sessions can run up to 15 minutes.

Therefore V2 should support:

```text
Primary TTS:
Gemini 3.1 Flash TTS

Overflow TTS:
Gemini 3.8 Live
```

but **not automatically treat the Live model as equivalent-quality TTS**.

The fallback should be benchmarked first.

---

# 28. Recommended TTS Routing

```text
                    TTS REQUEST
                         │
                         ▼
               Daily TTS budget?
                  /          \
                YES           NO
                 │             │
                 ▼             ▼
        Gemini 3.1 TTS   Gemini 3.8 Live
                 │             │
                 └──────┬──────┘
                        ▼
                  Target Audio
```

Default:

```text
Quality mode
→ Gemini 3.1 Flash TTS
```

Balanced mode:

```text
Use 3.1 TTS until budget is reached
→ 3.8 Live for overflow
```

Throughput mode:

```text
3.8 Live
→ larger chunks
```

The last mode should only be enabled after quality benchmarking.

---

# 29. Stage 8 — Audio Mixing

V2 should no longer simply replace the entire original audio.

At minimum:

```text
Original audio
       +
Dubbed speech
```

with speech ducking:

```text
Original audio
      ↓
duck during dubbed speech
      ↓
+ Persian speech
```

The original review specifically calls out preservation of background music/SFX, volume balancing, ducking, normalization and clipping as required concerns.

## V2

Implement:

```text
speech timeline
→ duck original mix
→ add dubbed speech
```

## V2.1

Add real dialogue/background separation.

---

# 30. Stage 9 — Final Rendering

Final graph:

```text
Video stream
     │
     ├─────────────── copy
     │
     ▼
Original audio
     │
     ▼
Ducking
     │
     +
     │
Dubbed segment track
     │
     ▼
Final audio
     │
     ▼
FFmpeg
     │
     ▼
Final MP4
```

The video stream should remain stream-copied whenever possible.

Only the audio should require processing.

---

# 31. New Domain Model

Replace the current small `TranslationStats`-centric model with:

```python
@dataclass
class DubbingSegment:
    id: str

    start_ms: int
    end_ms: int

    speaker_id: str

    source_text: str
    target_text: str | None

    generated_audio_path: Path | None

    target_audio_start_ms: int | None
    target_audio_end_ms: int | None

    alignment_confidence: float | None

    status: SegmentStatus
```

Then:

```python
@dataclass
class DubbingProject:
    project_id: str

    source_media: MediaInfo

    source_language: str
    target_language: str

    segments: list[DubbingSegment]

    translation_model: str
    tts_model: str

    pipeline_version: str
```

---

# 32. Job Manifest

Every project gets:

```text
.dub/
    jobs/
        <job-id>/
            manifest.json
            source/
            transcript/
            translation/
            tts/
            alignment/
            mix/
            output/
```

Example:

```json
{
  "job_id": "2026-09-20-001",
  "status": "tts",
  "source_duration_ms": 1210000,

  "models": {
    "transcribe": "gemini-3.5-transcribe",
    "translation": "gemini-3.8-flash",
    "tts": "gemini-3.1-flash-tts-preview"
  },

  "completed_stages": [
    "probe",
    "source_transcription",
    "segmentation",
    "translation"
  ]
}
```

This allows resume.

---

# 33. Artifact Graph

```text
source.mp4
   │
   └── source.wav
          │
          └── transcript.json
                 │
                 └── segments.json
                        │
                        └── translation.json
                               │
                               ├── tts/chunk-001.wav
                               ├── tts/chunk-002.wav
                               ├── ...
                               │
                               └── target-transcript.json
                                      │
                                      └── segment-timing.json
                                             │
                                             └── final-dialogue.wav
                                                    │
                                                    └── final.mp4
```

Every node should be independently cacheable.

---

# 34. Cache Keys

Each expensive stage gets a deterministic key.

Example:

```text
translation_key =
SHA256(
    source_transcript
    +
source_language
    +
target_language
    +
translation_prompt_version
    +
translation_model
)
```

TTS:

```text
tts_key =
SHA256(
    translated_chunk
    +
speaker_profile
    +
tts_prompt_version
    +
tts_model
)
```

This means:

```text
change translation
→ TTS invalidated

change TTS prompt
→ TTS invalidated

change video mux settings
→ translation remains cached
```

---

# 35. Project Structure

```text
app/
├── cli.py
├── config.py
├── errors.py
├── logging.py
│
├── domain/
│   ├── models.py
│   ├── enums.py
│   └── contracts.py
│
├── orchestration/
│   ├── runner.py
│   ├── quota.py
│   ├── planner.py
│   └── manifest.py
│
├── media/
│   ├── probe.py
│   ├── extract.py
│   ├── segment_audio.py
│   ├── timing.py
│   ├── mixing.py
│   └── render.py
│
├── transcription/
│   ├── service.py
│   ├── segmentation.py
│   └── providers/
│       └── gemini_transcribe.py
│
├── translation/
│   ├── service.py
│   ├── prompts.py
│   ├── validators.py
│   └── providers/
│       ├── gemini_flash.py
│       └── gemini_flash_lite.py
│
├── tts/
│   ├── service.py
│   ├── chunking.py
│   ├── prompts.py
│   └── providers/
│       ├── gemini_flash_tts.py
│       └── gemini_live.py
│
├── alignment/
│   ├── transcriber.py
│   ├── matcher.py
│   └── confidence.py
│
└── quality/
    ├── checks.py
    └── metrics.py
```

---

# 36. New CLI

Example:

```bash
python dub.py \
  --input source.mp4 \
  --output dubbed-fa.mp4 \
  --source-language en-US \
  --target-language fa-IR \
  --mode studio
```

Additional:

```bash
--mode fast
--mode studio
--tts-strategy quality
--tts-strategy balanced
--tts-strategy throughput
--voice narrator
--resume
--force-stage translation
```

---

# 37. Fast Mode

Do not delete the existing Live Translation path.

Keep:

```text
Fast Mode

Audio
 ↓
Gemini Live Translate
 ↓
Audio
 ↓
FFmpeg
```

This provides:

```text
preview
quick result
low engineering overhead
```

and becomes a useful comparison baseline.

---

# 38. Studio Mode

New default for quality:

```text
Studio Mode

MP4
 ↓
FFmpeg
 ↓
Gemini 3.5 Transcribe
 ↓
Segment IR
 ↓
Gemini 3.8 Flash
 ↓
Dubbing Script
 ↓
Gemini 3.1 Flash TTS
 ↓
Target Alignment
 ↓
Timing Planner
 ↓
Mix
 ↓
FFmpeg
```

---

# 39. Estimated API Calls

## 5-minute video

```text
Source STT              1
Translation             1
TTS                     2
Target alignment STT    1
--------------------------------
                        5
```

## 10-minute video

```text
STT                     1
Translation             1
TTS                     4
Alignment               1
--------------------------------
                        7
```

## 20-minute video

```text
STT                     1
Translation             1
TTS                     ~7–8
Alignment               1
--------------------------------
                        ~10–11
```

## 30-minute video

```text
STT                     1
Translation             1
Primary TTS             up to 8
Overflow TTS            optional
Alignment               1
```

The planner must decide dynamically whether to use:

```text
larger primary TTS chunks
```

or:

```text
3.8 Live overflow
```

rather than blindly exceeding the daily TTS quota.

---

# 40. Quota Planner

Create:

```python
class QuotaPlanner:
    def plan(
        self,
        duration_seconds: float,
        models: ModelRegistry,
    ) -> DubbingExecutionPlan:
        ...
```

Output:

```python
@dataclass
class DubbingExecutionPlan:
    source_stt_requests: int
    translation_requests: int
    primary_tts_chunks: int
    fallback_tts_chunks: int
    target_alignment_requests: int

    estimated_api_calls: int
```

The planner must know:

```text
today's remaining quota
```

not only the model's theoretical quota.

---

# 41. Important Optimization: Whole-Script Translation

For translation, the planner should prefer:

```text
1 request
```

and only split when necessary.

Decision tree:

```text
Estimate input tokens
        ↓
< 900K?
        │
       YES
        ↓
Estimate output tokens
        ↓
< 55K?
        │
       YES
        ↓
ONE REQUEST
```

Otherwise:

```text
semantic chapter split
```

This leaves headroom below the hard model limits.

`Gemini 3.8 Flash` currently exposes a 1M-token input context and 64K output limit.

---

# 42. Translation Chunking If Required

If one video is too large:

```text
Video
 ↓
Chapter detector
 ↓
Chapter 1
Chapter 2
Chapter 3
```

Do not split arbitrarily every 5 minutes.

Prefer:

```text
topic
speaker
paragraph
scene
natural narrative boundary
```

Each translation chunk should still include:

```text
previous segment context
next segment context
global terminology
speaker mapping
```

so boundaries do not destroy context.

---

# 43. TTS Voice Profiles

Create reusable:

```python
@dataclass
class VoiceProfile:
    id: str
    model: str

    voice_name: str

    audio_profile: str
    scene: str
    director_notes: str
```

Example:

```json
{
  "id": "fa-narrator-01",
  "voice_name": "Kore",
  "audio_profile": "Natural Iranian Persian male narrator...",
  "scene": "Technical educational YouTube video",
  "director_notes": "Conversational, calm..."
}
```

Every TTS chunk uses the same profile.

This should improve consistency across chunks.

---

# 44. Multi-Speaker Strategy

Source:

```text
spk_1
spk_2
spk_3
```

Map to:

```text
spk_1 → Voice A
spk_2 → Voice B
spk_3 → Voice C
```

The TTS layer supports multi-speaker generation, so this should be investigated during V2 implementation rather than creating one API request per speaker.

If a provider's speaker limit becomes restrictive, the chunk planner can split by speaker continuity.

---

# 45. Quality Gates

Every stage gets deterministic checks.

## Transcript

```text
missing timestamps
overlapping timestamps
speaker IDs invalid
empty transcript
```

## Translation

```text
segment count mismatch
ID missing
timestamp modified
empty target
unexpected language
```

## TTS

```text
empty audio
unexpected duration
alignment confidence low
missing segment
```

## Final audio

```text
clipping
duration mismatch
silence
invalid sample rate
```

## Final video

```text
video exists
audio exists
duration valid
streams valid
```

The original specification explicitly requires validation and automatic QA around transcription, timing, mixing and final rendering.

---

# 46. Failure Recovery

Every stage becomes resumable:

```text
SOURCE_READY
TRANSCRIBED
SEGMENTED
TRANSLATED
TTS_PARTIAL
ALIGNED
TIMED
MIXED
RENDERED
COMPLETED
```

Example failure:

```text
TTS chunk 06 failed
```

Resume:

```text
chunks 01–05 cached
chunk 06 retry
chunks 07–08 cached
```

No reason to repeat transcription or translation.

---

# 47. Testing Plan

## Unit

Test:

```text
segment builder
chunk planner
quota planner
translation schema validator
token estimator
text alignment
timing solver
cache key generation
```

## Integration

Have a real 2–5 minute fixture.

Validate:

```text
source STT
translation
TTS
alignment
final audio
final video
```

## Golden fixture

Store:

```text
expected transcript
expected segment IDs
expected translation structure
expected timing ranges
```

Do not byte-compare generated TTS audio.

---

# 48. First Implementation Phase

## Phase 1 — Foundation

Implement:

```text
DubbingProject
DubbingSegment
JobManifest
ArtifactStore
QuotaPlanner
```

No model changes yet.

---

# 49. Phase 2 — Replace Live Translation Core

Implement:

```text
GeminiTranscribeProvider
GeminiTranslationProvider
```

and create:

```text
source transcript
→ segment IR
→ translated script
```

At this point:

```text
no TTS yet
```

Validate the script.

---

# 50. Phase 3 — Batched TTS

Implement:

```text
TTSChunkPlanner
GeminiFlashTTSProvider
VoiceProfile
TTS artifact cache
```

Produce:

```text
tts/chunk-001.wav
tts/chunk-002.wav
...
```

No final video yet.

---

# 51. Phase 4 — Target Alignment

Implement:

```text
Gemini 3.5 Transcribe
        ↓
target words
        ↓
sequence matcher
        ↓
segment audio boundaries
```

This is the point where the new timing architecture becomes operational.

---

# 52. Phase 5 — Timing + Mixing

Implement:

```text
segment placement
local atempo
silence padding
ducking
normalization
mixing
```

Remove:

```text
global atempo
```

from the default Studio pipeline.

---

# 53. Phase 6 — Final Render

Implement:

```text
stream copy video
encoded final audio
metadata
validation
atomic output replacement
```

---

# 54. Phase 7 — Quota-Aware Fallback

Add:

```text
Gemini 3.8 Live
```

as TTS overflow provider.

Benchmark against:

```text
Gemini 3.1 Flash TTS
```

before enabling it by default.

The Live model supports text input and audio output and has a 15-minute audio-only session limit, making it technically viable as an overflow generator for several-minute chunks.

---

# 55. Phase 8 — Fast Mode

Keep/rework the existing Live Translate implementation as:

```text
fast-preview
```

rather than the primary production dubbing engine.

---

# 56. V2 Acceptance Criteria

A V2 release should be considered complete only when:

```text
✓ Source audio is transcribed with timestamps
✓ Speaker information is available
✓ Entire script can be translated in one request
✓ Segment IDs survive translation unchanged
✓ TTS works in multi-segment chunks
✓ No segment-by-segment API calls
✓ Generated audio can be aligned back to translated segments
✓ Timing is local, not global
✓ Original audio can be ducked
✓ Pipeline can resume
✓ Artifacts are cached
✓ Quotas are respected
✓ Failed chunks can be retried independently
✓ Final media is validated
✓ Fast mode remains available
```

---

# 57. What V2 Should NOT Do

Do not add yet:

```text
web UI
distributed workers
Redis
Celery
PostgreSQL
microservices
complex workflow engine
```

The problem is still fundamentally a local media pipeline.

A JSON manifest plus artifact directory is sufficient for V2.

---

# 58. Final Architecture

```text
                         ┌──────────────┐
                         │   INPUT MP4  │
                         └─────────────┘
                                │
                                ▼
                         ┌──────────────┐
                         │    FFmpeg    │
                         │  Audio Prep  │
                         └─────────────┘
                                │
                                ▼
                  ┌──────────────────────────┐
                  │ Gemini 3.5 Transcribe    │
                  │                          │
                  │ words                    │
                  │ timestamps               │
                  │ speakers                 │
                  └────────────┬─────────────┘
                               │
                               ▼
                    ┌────────────────────┐
                    │ Local Segmenter    │
                    └─────────┬──────────┘
                              │
                              ▼
                     ┌─────────────────┐
                     │ Dubbing Script  │
                     └────────┬────────┘
                              │
                              ▼
                    ┌─────────────────────┐
                    │ Gemini 3.8 Flash    │
                    │ Whole-script        │
                    │ translation        │
                    └────────────────────┘
                               │
                               ▼
                     ┌─────────────────┐
                     │ Translation IR  │
                     └────────┬────────┘
                              │
                         TTS Chunker
                              │
               ┌──────────────┼──────────────┐
               ▼              ▼              ▼
           TTS Chunk 1    TTS Chunk 2    TTS Chunk N
               │              │              │
               └──────────────┼──────────────┘
                              ▼
                      Combined TTS Audio
                              │
                              ▼
                  Gemini 3.5 Transcribe
                              │
                              ▼
                    Target Word Timeline
                              │
                              ▼
                     Text Alignment
                              │
                              ▼
                  Per-Segment Audio Files
                              │
                              ▼
                     Timing Planner
                              │
                              ▼
                      Audio Ducking
                              │
                              ▼
                         Final Mix
                              │
                              ▼
                           FFmpeg
                              │
                              ▼
                        Final MP4
```

---

# 59. The Key Architectural Insight

The clever part of V2 is that we **do not need one API request per sentence to achieve sentence-level synchronization**.

Instead:

```text
               SOURCE

        1 STT request
              ↓
       200 segments
              ↓
      1 Translation request
              ↓
       200 translations
              ↓
        8 TTS requests
              ↓
       combined audio
              ↓
        1 alignment STT
              ↓
      200 real timestamps
```

This gives us:

```text
semantic context
+
high translation quality
+
voice consistency
+
segment-level synchronization
+
low API request count
```

without turning the quota into the bottleneck.

---

# 60. Recommended Default Policy

For V2, I would make this the hard default:

```text
MODE
Studio

SOURCE STT
Gemini 3.5 Transcribe

TRANSLATION
Gemini 3.8 Flash
1 whole-script request

TRANSLATION QA
inside same request

REPAIR
Gemini 3.5 Flash-Lite
only if required

TTS
Gemini 3.1 Flash TTS
150–180 sec chunks

TTS RESERVE
20% of daily quota

OVERFLOW
Gemini 3.8 Live

TARGET ALIGNMENT
Gemini 3.5 Transcribe
1 post-TTS request per ≤30 min

TIMING
segment-level

MIXING
duck original + dubbed speech

CACHE
every expensive artifact

GLOBAL ATEMPO
removed from default pipeline
```

The most important implementation choice is therefore:

> **Translation should be whole-script; TTS should be chunk-level; synchronization should be reconstructed after TTS rather than attempting to make TTS itself produce exact timestamps.**

That gives the project the quality/control benefits of a segmented dubbing architecture while respecting the very different rate limits of the Google models you actually have.