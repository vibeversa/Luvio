"""Build a scratch Studio fixture (running / failed / completed / fresh jobs)
under a temp base_dir so the UI can be checked against every state without
touching real project data. Not part of the test suite.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("GOOGLE_API_KEY", "scratch-key")

from app.orchestration import manifest as v2manifest
from app.orchestration.runner import save_project
from app.domain.models import DubbingProject, DubbingSegment
from app.domain.enums import SegmentStatus, STAGE_ORDER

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
        return "regenerate", int(src_ms * 1.34)   # hard overflow
    if i == 2:
        return "atempo", int(src_ms * 1.08)       # gentle stretch
    if i == 1:
        return "rewrite", int(src_ms * 1.15)      # mid-severity
    return "accept", int(src_ms * 1.01)


def build(job_id, status, completed, failed_stage=None, error=None, duration_ms=90000):
    job_dir = BASE / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    src = job_dir.parent.parent / "uploads" / f"{job_id}.mp4"
    src.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        shutil.copy2(REPO / "videos" / "youtube_short_1.mp4", src)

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

    # Write the artifacts each completed stage is verified against, so the
    # Studio's defensive on-disk check reports them as genuinely complete.
    def put(rel, src):
        dst = job_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    if "SOURCE_READY" in completed:
        put("source/audio.wav", REPO / ".dub" / "jobs" / "youtube_short_1" / "source" / "audio.wav")
    if "TRANSCRIBED" in completed:
        put("transcript/words.json", REPO / ".dub" / "jobs" / "youtube_short_1" / "transcript" / "words.json")
    if "TRANSLATED" in completed:
        put("translation/translation.json", REPO / ".dub" / "jobs" / "youtube_short_1" / "translation" / "translation.json")
    if "TTS_PARTIAL" in completed:
        for wav in (REPO / ".dub" / "jobs" / "youtube_short_1" / "tts").glob("*.wav"):
            put(f"tts/{wav.name}", wav)
    if "ALIGNED" in completed or "TIMED" in completed:
        for wav in (REPO / ".dub" / "jobs" / "youtube_short_1" / "alignment" / "segments").glob("*.wav"):
            put(f"alignment/segments/{wav.name}", wav)
    if "MIXED" in completed:
        put("mix/mixed.wav", REPO / ".dub" / "jobs" / "youtube_short_1" / "mix" / "mixed.wav")
        put("mix/background.wav", REPO / ".dub" / "jobs" / "youtube_short_1" / "mix" / "background.wav")
        put("mix/dialogue.wav", REPO / ".dub" / "jobs" / "youtube_short_1" / "mix" / "dialogue.wav")
    if "RENDERED" in completed or "COMPLETED" in completed:
        put("output/final.mp4", REPO / "videos" / "youtube_short_3_dubbed_1.mp4")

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

    return job_dir


# Running: mid-pipeline, currently translating.
build("pasta_tutorial", "TRANSLATED", ["SOURCE_READY", "TRANSCRIBED", "SEGMENTED"], duration_ms=640000)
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
# Completed, with a real renderable artifact.
done = build("keynote_2025", "COMPLETED", [s.value for s in STAGE_ORDER], duration_ms=1820000)
mf = v2manifest.load_manifest(done)
mf.artifacts["final"] = "output/final.mp4"
mf.artifacts["mixed"] = "mix/mixed.wav"
v2manifest.save_manifest(done, mf)
# Never started.
build("startup_pitch", "SOURCE_READY", ["SOURCE_READY"], duration_ms=1240000)

print(f"fixture ready at {BASE}")
for p in sorted((BASE / "jobs").iterdir()):
    print("  ", p.name)
