"""Tests verifying the architectural and bug improvements from improve.md."""
from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path
import pytest

from app.errors import (
    AlignmentQualityError,
    ConfigurationError,
    TimingOverflowError,
    TranscriptionTimingError,
)
from app.ffmpeg import PAD_TOLERANCE_SECONDS
from app.media.mixing import (
    assemble_dialogue_track,
    mix_pcm,
    normalize_and_limit,
    peak,
)
from app.media.segment_audio import (
    _apply_fade,
    _nearest_zero_crossing,
    split_wav,
)
from app.orchestration.manifest import (
    JobManifest,
    _validate_artifact,
    create_job,
    is_stage_complete,
    job_dir_for,
    load_manifest,
    mark_stage_complete,
    save_manifest,
)
from app.transcription.providers.gemini_transcribe import words_from_response


def _tone(path: Path, seconds: float, freq: float = 440.0, rate: int = 24000, amp: int = 8000) -> Path:
    n = int(seconds * rate)
    frames = struct.pack(
        f"<{n}h",
        *[int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)],
    )
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


class TestImprovementAudits:
    def test_bug4_nearest_zero_crossing(self):
        # Create a signal that crosses zero at sample 50
        samples = [i - 50 for i in range(100)]
        frames = struct.pack(f"<{len(samples)}h", *samples)
        # Search for zero crossing starting from sample 45 within search radius 10
        zc = _nearest_zero_crossing(frames, width=2, idx_samples=45, search_samples=10)
        assert abs(zc - 50) <= 1

    def test_bug4_apply_fade(self):
        samples = [1000] * 100
        faded = _apply_fade(samples, fade_samples=10)
        # First sample should be 0, gradually ramping up
        assert faded[0] == 0
        assert faded[5] == 500
        assert faded[9] == 900
        assert faded[10] == 1000
        # Last sample should ramp down
        assert faded[-1] == 0

    def test_bug4_split_wav_applies_fade_and_zero_crossing(self, tmp_path: Path):
        src = _tone(tmp_path / "src.wav", 1.0)
        out_dir = tmp_path / "splits"
        splits = split_wav(src, [("seg_1", 100, 500)], out_dir)
        wav_path = splits["seg_1"]
        assert wav_path.exists()
        with wave.open(str(wav_path), "rb") as w:
            frames = w.readframes(w.getnframes())
            n = len(frames) // 2
            samples = struct.unpack(f"<{n}h", frames)
            # Boundary should be faded in smoothly
            assert samples[0] == 0

    def test_bug5_assemble_dialogue_track_performance(self):
        # 1-second track at 8000Hz
        pcm_1 = struct.pack("<4h", 100, 200, 300, 400)
        track = assemble_dialogue_track(1.0, [(0.5, pcm_1)], sample_rate=8000)
        assert len(track) == 16000  # 8000 samples * 2 bytes
        # Offset 0.5s * 8000 = 4000 samples = 8000 bytes
        samples = struct.unpack("<8000h", track)
        assert samples[4000] == 100
        assert samples[4001] == 200
        assert samples[4002] == 300
        assert samples[4003] == 400
        assert samples[0] == 0

    def test_bug7_mix_pcm_preserves_headroom_before_normalization(self):
        # High dialogue and high bed summing beyond 32767
        dialogue = [25000, 25000]
        bed = [20000, 20000]
        mixed = mix_pcm(dialogue, bed)
        # Should NOT be clipped to 32767 at this stage!
        assert mixed == [45000, 45000]

        # Normalization brings the peak to target_peak (30000) without clipping distortion
        normalized = normalize_and_limit(mixed, target_peak=30000)
        assert peak(normalized) == 30000
        assert all(abs(s) <= 32767 for s in normalized)

    def test_bug3_manifest_validation_rejects_missing_or_corrupt_artifacts(self, tmp_path: Path):
        job_dir, manifest = create_job(tmp_path, job_id="test_job")

        # Create a valid wav and valid json inside job_dir
        valid_wav = job_dir / "source" / "valid.wav"
        _tone(valid_wav, 0.5)
        valid_json = job_dir / "source" / "valid.json"
        valid_json.write_text(json.dumps({"key": "val"}), encoding="utf-8")

        # Create corrupted / empty artifacts
        empty_wav = job_dir / "source" / "empty.wav"
        empty_wav.touch()
        corrupt_json = job_dir / "source" / "corrupt.json"
        corrupt_json.write_text("{broken json", encoding="utf-8")

        assert _validate_artifact(valid_wav) is True
        assert _validate_artifact(valid_json) is True
        assert _validate_artifact(empty_wav) is False
        assert _validate_artifact(corrupt_json) is False

        # Attempting to mark complete with invalid artifact raises ValueError
        with pytest.raises(ValueError, match="missing artifact"):
            mark_stage_complete(job_dir, "SOURCE_READY", {"audio": str(empty_wav.relative_to(job_dir))})

        # Marking with valid artifact succeeds
        mark_stage_complete(job_dir, "SOURCE_READY", {"audio": str(valid_wav.relative_to(job_dir))})
        assert is_stage_complete(job_dir, "SOURCE_READY") is True

        # If the artifact is deleted later, is_stage_complete returns False on resume check
        valid_wav.unlink()
        assert is_stage_complete(job_dir, "SOURCE_READY") is False

    def test_bug9_words_from_response_rejects_fabricated_timestamps(self):
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "Hello world without timestamps."}
                        ]
                    }
                }
            ]
        }
        with pytest.raises(TranscriptionTimingError):
            words_from_response(payload)

    def test_bug6_pad_tolerance_constant(self):
        assert PAD_TOLERANCE_SECONDS == 0.5

    @pytest.mark.parametrize("bad_id", ["..", "../evil", "foo/bar", "foo\\bar", "", None])
    def test_v2_job_dir_for_sanitization(self, tmp_path: Path, bad_id):
        with pytest.raises(ValueError):
            job_dir_for(tmp_path, bad_id)
