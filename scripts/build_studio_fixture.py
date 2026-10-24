"""Build a scratch Studio fixture (running / failed / completed / fresh jobs)
under a temp base_dir so the UI can be checked against every state without
touching real project data. Not part of the test suite.

Usage:  python scripts/build_studio_fixture.py <temp-base-dir>

HARD RULE: point this at a throwaway directory. The jobs it builds are meant to
be deleted, cancelled and clicked through freely — never against real job data.
See the destructive-action rule in AGENTS.md.

Everything is written through the app's own writers (`save_manifest`,
`add_manual_override`, `save_project`) and every media artifact is synthesised
here, so the fixture is self-contained: it does not copy from, or depend on,
any existing job on disk.
"""

import json
import math
import os
import shutil
import struct
import sys
import time
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("GOOGLE_API_KEY", "scratch-key")

from app.domain.enums import STAGE_ORDER, SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.orchestration import manifest as v2manifest
from app.orchestration.runner import save_project

BASE = Path(sys.argv[1] if len(sys.argv) > 1 else REPO / ".studio-fixture")
if BASE.exists():
    shutil.rmtree(BASE)

now = time.time()
SRC_EN = [
    "Hey everyone, welcome back to the channel!",
    "Today we are walking through the streets of Tokyo.",
    "The energy here is absolutely incredible.",
    "You can hear the sounds of the city everywhere.",
    "And the food... oh man, the food is amazing.",
    "Let me show you this little ramen shop.",
    "They have been making ramen here for forty years.",
    "The smell alone is worth the trip.",
]
FA = [
    "سلام به همه، خوش آمدید!",
    "امروز در خیابان‌های توکیو قدم می‌زنیم.",
    "انرژی اینجا فوق‌العاده است.",
    "صدای شهر را در همه جا می‌شنوید.",
    "و غذا... وای، غذا بی‌نظیر است.",
    "بیایید این رستوران رامن کوچک را ببینیم.",
    "چهل سال است اینجا رامن درست می‌کنند.",
    "تنها بوی آن ارزش سفر را دارد.",
]


def timing_target(i, src_ms):
    """Map the pipeline's own thresholds onto plausible TTS durations.

    accept <=5%, atempo 5-10%, rewrite 10-20%, regenerate >20%.
    """
    if i == 4:
        return "regenerate", int(src_ms * 1.34)  # hard overflow
    if i == 2:
        return "atempo", int(src_ms * 1.08)  # gentle stretch
    if i == 1:
        return "rewrite", int(src_ms * 1.15)  # mid-severity
    return "accept", int(src_ms * 1.01)


def write_tone_wav(path, seconds, freq=220.0, rate=8000, cap_seconds=20.0):
    """Synthesise a real, decodable mono WAV.

    `is_stage_complete()` opens each artifact with `wave.open` and requires
    nframes > 0, so a placeholder must be a genuine WAV rather than an empty
    file. A quiet tone is enough: nothing renders it audibly.

    Length is capped because a fixture only has to be structurally valid, and
    synthesising 30 minutes of audio sample-by-sample is needlessly slow. The
    sample rate is also low for the same reason.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    n = max(1, int(min(seconds, cap_seconds) * rate))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        # One period of the tone, tiled to length: no per-sample Python loop.
        period = max(1, int(rate / freq))
        cycle = b"".join(struct.pack("<h", int(1200 * math.sin(2 * math.pi * k / period))) for k in range(period))
        repeats = n // period + 1
        w.writeframes((cycle * repeats)[: n * 2])


def build(job_id, status, completed, failed_stage=None, error=None, duration_ms=90000, approved_segments=()):
    job_dir = BASE / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # A sample clip is copied INTO the scratch dir so the player has a real
    # source. The original under videos/ is only ever read.
    src = job_dir.parent.parent / "uploads" / f"{job_id}.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        sample = REPO / "videos" / "youtube_short_1.mp4"
        if sample.is_file():
            shutil.copy2(sample, src)
        else:
            print(f"  note: {sample} not found; {job_id} has no source clip")

    m = v2manifest.JobManifest(
        job_id=job_id,
        input_path=str(src),
        source_language="en",
        target_language="fa",
        source_duration_ms=duration_ms,
        status=status,
    )
    m.completed_stages = list(completed)
    m.failed_stage = failed_stage
    m.error = error
    m.created_at = now - 7200
    m.updated_at = now - 1800
    m.models = {
        "transcribe": "gemini-3.5-transcribe",
        "translation": "gemini-3.8-flash",
        "tts": "gemini-3.1-flash-tts-preview",
        "voice": "Kore",
        "context": "travel_vlog",
    }
    m.artifacts = {"audio": "source/audio.wav"}
    v2manifest.save_manifest(job_dir, m)

    # Synthesise the artifacts each completed stage is verified against, so the
    # Studio's defensive on-disk check reports them as genuinely complete
    # without borrowing anything from a real job.
    dur_s = duration_ms / 1000.0

    if "SOURCE_READY" in completed:
        write_tone_wav(job_dir / "source" / "audio.wav", dur_s, 180.0)
    if "TRANSCRIBED" in completed:
        words = job_dir / "transcript" / "words.json"
        words.parent.mkdir(parents=True, exist_ok=True)
        step = duration_ms // max(1, len(SRC_EN))
        words.write_text(
            json.dumps(
                {
                    "words": [
                        {
                            "word": w,
                            "start_ms": i * step + j,
                            "end_ms": i * step + j + 180,
                            "speaker_id": "spk_1",
                        }
                        for i, text in enumerate(SRC_EN)
                        for j, w in enumerate(text.split())
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    if "TRANSLATED" in completed:
        tr = job_dir / "translation" / "translation.json"
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.write_text(
            json.dumps(
                {f"S{i + 1:04d}": {"target_text": fa, "target_language": "fa"} for i, fa in enumerate(FA)},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    if "TTS_PARTIAL" in completed:
        # One WAV per planned chunk, which is what is_stage_complete() checks.
        chunk_seconds = max(1.0, dur_s / 4.0)
        for n in range(1, 5):
            write_tone_wav(job_dir / "tts" / f"chunk-chunk-{n:03d}.wav", chunk_seconds, 200.0 + n * 20)
    if "ALIGNED" in completed or "TIMED" in completed:
        seg_seconds = max(0.4, dur_s / max(1, len(SRC_EN)))
        for i in range(len(SRC_EN)):
            write_tone_wav(job_dir / "alignment" / "segments" / f"S{i + 1:04d}.wav", seg_seconds, 240.0)
    if "MIXED" in completed:
        write_tone_wav(job_dir / "mix" / "mixed.wav", dur_s, 200.0)
        write_tone_wav(job_dir / "mix" / "background.wav", dur_s, 90.0)
        write_tone_wav(job_dir / "mix" / "dialogue.wav", dur_s * 0.6, 260.0)

    if "SEGMENTED" in completed or status in ("FAILED", "COMPLETED"):
        segs = []
        step = duration_ms // len(SRC_EN)
        for i, (en, fa) in enumerate(zip(SRC_EN, FA)):
            start = i * step
            end = start + step - 200
            _, target = timing_target(i, end - start)
            # Failed job: two segments never aligned (confidence 0), the rest did.
            conf = 0.0 if (job_id == "tokyo_streets" and i in (0, 4)) else round(0.82 + 0.02 * (i % 6), 2)
            segs.append(
                DubbingSegment(
                    id=f"S{i + 1:04d}",
                    start_ms=start,
                    end_ms=end,
                    speaker_id="spk_1",
                    source_text=en,
                    target_text=fa,
                    target_audio_start_ms=start,
                    target_audio_end_ms=start + target,
                    alignment_confidence=conf,
                    status=SegmentStatus.TIMED,
                )
            )
        save_project(job_dir, DubbingProject(project_id=job_id, source_media=str(src), segments=segs))

    # segment-timing.json drives the fit classification.
    timing = []
    step = duration_ms // len(SRC_EN) - 200
    for i in range(len(SRC_EN)):
        action, tgt = timing_target(i, step)
        ratio = round(tgt / step, 3) if action == "atempo" else None
        timing.append(
            {
                "segment_id": f"S{i + 1:04d}",
                "source_ms": step,
                "target_ms": tgt,
                "deviation": round(abs(tgt - step) / step, 3),
                "action": action,
                "forced_ratio": ratio,
            }
        )
    tf = job_dir / "mix" / "segment-timing.json"
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.write_text(json.dumps(timing, indent=2), encoding="utf-8")

    # Manually approved segments, recorded through the app's own override
    # writer. `classifySegmentFit()` reports any segment with an ALIGNED
    # override as `approved` regardless of its timing score, which is how the
    # UI reaches the approved fit state in a fixture.
    for seg_id in approved_segments:
        v2manifest.add_manual_override(
            job_dir,
            stage="ALIGNED",
            segment_id=seg_id,
            original_confidence=0.0,
            approved_by="fixture",
            reason="Audited in Studio player — pronunciation acceptable",
        )

    return job_dir


# Running: mid-pipeline, currently translating.
build("pasta_tutorial", "TRANSLATED", ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"], duration_ms=640000)

# Mixed fit states in one list: a spread of good, tight, approved and overflow
# rows, so the segment list can be reviewed with every badge and gauge visible.
# Approved segments deliberately sit on rows that would otherwise be tight or
# overflow, which is the real-world case — a human overrode a bad auto-fit.
build(
    "gauge_showcase",
    "TIMED",
    ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL", "ALIGNED", "TIMED"],
    duration_ms=905000,
    approved_segments=["S0006", "S0007", "S0008"],
)
# Failed at ALIGNED on the real low-confidence gate.
build(
    "tokyo_streets",
    "FAILED",
    ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED", "TRANSLATED", "TTS_PARTIAL"],
    failed_stage="ALIGNED",
    error=(
        "[ALIGNMENT_QUALITY_ERROR] Alignment confidence below threshold for "
        "S0005(0.31), S0001(0.44). Accept the alignment in Studio or regenerate the TTS chunk."
    ),
    duration_ms=905000,
)
# Completed, with a real renderable artifact. The finished MP4 is copied from
# the repo's own sample render (videos/), not from any job directory.
done = build("keynote_2025", "COMPLETED", [s.value for s in STAGE_ORDER], duration_ms=1820000)
mf = v2manifest.load_manifest(done)
mf.artifacts["final"] = "output/final.mp4"
mf.artifacts["mixed"] = "mix/mixed.wav"
v2manifest.save_manifest(done, mf)
_sample_render = REPO / "videos" / "youtube_short_3_dubbed_1.mp4"
_final_dst = done / "output" / "final.mp4"
_final_dst.parent.mkdir(parents=True, exist_ok=True)
if _sample_render.is_file():
    shutil.copy2(_sample_render, _final_dst)
else:
    # RENDERED/COMPLETED are verified against output/final.mp4, so leave a
    # placeholder rather than claiming a stage complete with no artifact.
    _final_dst.write_bytes(b"\x00" * 2048)
    print(f"  note: {_sample_render.name} not found; wrote a placeholder final.mp4")
# Never started.
build("startup_pitch", "SOURCE_READY", ["SOURCE_READY"], duration_ms=1240000)

print(f"fixture ready at {BASE}")
for p in sorted((BASE / "jobs").iterdir()):
    print("  ", p.name)
