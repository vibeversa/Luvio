"""Phase 5 tests: segment timing + envelope mixing (local only)."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from app.domain.enums import SegmentStatus
from app.domain.models import DubbingProject, DubbingSegment
from app.media import mixing as m
from app.media.timing import (
    apply_timings,
    fit_segments_atempo,
    load_timings,
    plan_project,
    plan_timing,
    regenerate_ids,
    rewrite_ids,
    save_timings,
)


def _seg(i: int, src_ms: int, tgt_ms: int | None) -> DubbingSegment:
    return DubbingSegment(
        id=f"S{i + 1:04d}",
        start_ms=i * 5000,
        end_ms=i * 5000 + src_ms,
        speaker_id="spk_1",
        source_text="src",
        target_text="tgt",
        target_audio_start_ms=0 if tgt_ms is not None else None,
        target_audio_end_ms=tgt_ms if tgt_ms is not None else None,
        status=SegmentStatus.ALIGNED,
    )


def _project(pairs: list[tuple[int, int | None]]) -> DubbingProject:
    segs = [_seg(i, src, tgt) for i, (src, tgt) in enumerate(pairs)]
    return DubbingProject(project_id="p1", source_media="in.mp4", segments=segs)


def test_thresholds():
    assert plan_timing("S1", 2800, 2700).action == "accept"  # 3.6%
    assert plan_timing("S1", 2800, 2950).action == "atempo"  # 5.4%
    assert plan_timing("S1", 2800, 3200).action == "rewrite"  # 14%
    assert plan_timing("S1", 2800, 3800).action == "regenerate"  # 36%
    assert plan_timing("S1", 2800, 2000).action == "regenerate"  # too short also flags
    with pytest.raises(ValueError):
        plan_timing("S1", 0, 100)


def test_stretch_ratio_only_for_atempo():
    assert plan_timing("S1", 1000, 1000).stretch_ratio == 1.0
    assert plan_timing("S1", 1000, 1070).stretch_ratio == pytest.approx(1.07)
    assert plan_timing("S1", 1000, 1500).stretch_ratio == 1.0  # rewrite: no forced fit


def test_plan_project_and_selectors():
    p = _project([(2800, 2700), (2800, 2950), (2800, 3200), (2800, 3800)])
    timings = plan_project(p)
    assert [t.action for t in timings] == ["accept", "atempo", "rewrite", "regenerate"]
    assert rewrite_ids(timings) == ["S0003"]
    assert regenerate_ids(timings) == ["S0004"]
    apply_timings(p, timings)
    assert all(s.status == SegmentStatus.TIMED for s in p.segments)


def test_plan_project_requires_alignment():
    p = _project([(2800, None)])
    with pytest.raises(ValueError, match="align before timing"):
        plan_project(p)


def test_save_load_timings_roundtrip(tmp_path: Path):
    p = _project([(2800, 2700)])
    timings = plan_project(p)
    loaded = load_timings(save_timings(timings, tmp_path / "segment-timing.json"))
    assert loaded == timings


def _tone(path: Path, seconds: float, rate: int = 24000, amp: int = 8000) -> Path:
    n = int(seconds * rate)
    frames = struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


def _const(path: Path, seconds: float, value: int, rate: int = 24000) -> Path:
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n}h", *[value] * n))
    return path


def test_fit_copies_when_ratio_one(tmp_path: Path):
    src = _tone(tmp_path / "S0001.wav", 1.0)
    out = fit_segments_atempo(
        Path("ffmpeg"),
        {"S0001": plan_timing("S0001", 1000, 1000)},
        {"S0001": src},
        tmp_path / "fitted",
    )
    assert out["S0001"].read_bytes() == src.read_bytes()


def test_fit_missing_input_raises(tmp_path: Path):
    with pytest.raises(Exception, match="missing"):
        fit_segments_atempo(
            Path("ffmpeg"),
            {"S0001": plan_timing("S0001", 1000, 1000)},
            {"S0001": tmp_path / "nope.wav"},
            tmp_path / "fitted",
        )


def test_render_dialogue_places_at_source_starts(tmp_path: Path):
    p = _project([(2000, 1000), (2000, 1000)])
    a = _const(tmp_path / "a.wav", 1.0, 8000)
    fitted = {"S0001": a, "S0002": a}
    out = m.render_dialogue_track(p, fitted, tmp_path / "dialogue.wav")
    pcm, rate = m.read_wav(out)
    assert m.wav_duration_ms(out) == pytest.approx(7000, abs=10)
    assert m._samples_at(pcm, rate, 500) > 1000  # inside S0001
    assert m._samples_at(pcm, rate, 3000) < 100  # gap silence
    assert m._samples_at(pcm, rate, 5500) > 1000  # inside S0002


def test_envelope_ducks_only_under_speech():
    env = m.ducking_envelope(1000, [(400, 600)], duck_gain=0.1, attack_samples=0, release_samples=0)
    assert all(g == 1.0 for g in env[:400])
    assert all(g == pytest.approx(0.1) for g in env[400:600])
    assert all(g == 1.0 for g in env[600:])


def test_envelope_ramps_monotonic():
    env = m.ducking_envelope(1000, [(400, 600)], duck_gain=0.1, attack_samples=100, release_samples=100)
    attack = env[400:500]
    assert attack[0] == pytest.approx(1.0) and attack[-1] < attack[0]
    assert all(b <= a for a, b in zip(attack, attack[1:]))
    release = env[600:700]
    assert all(b >= a for a, b in zip(release, release[1:]))
    assert release[-1] < 1.0 and env[700] == pytest.approx(1.0)


def test_resample_steady_signal(tmp_path: Path):
    pcm = struct.pack("<100h", *[1000] * 100)
    out = m.resample_mono_s16(pcm, 16000, 24000)
    assert len(out) // 2 == pytest.approx(150, abs=1)
    assert all(abs(s - 1000) < 5 for s in m._unpack(out))


def test_mix_final_ducks_bed_adds_dialogue(tmp_path: Path):
    rate = 24000
    dialogue = _const(tmp_path / "dialogue.wav", 4.0, 5000, rate)
    bed = _const(tmp_path / "bed.wav", 4.0, 4000, rate)
    out = m.mix_final(
        dialogue,
        bed,
        tmp_path / "mixed.wav",
        [(1000, 2000)],
        bed_db=-20.0,
        attack_ms=0,
        release_ms=0,
        target_peak=9000,  # peak IS 9000 -> gain 1.0
    )
    pcm, _ = m.read_wav(out)
    outside = m._samples_at(pcm, rate, 500)  # bed 4000 + dialogue 5000
    inside = m._samples_at(pcm, rate, 1500)  # bed 400 + dialogue 5000
    assert outside == pytest.approx(9000, abs=500)
    assert inside == pytest.approx(5400, abs=500)
    assert inside < outside  # ducking audible


def test_mix_final_no_clipping(tmp_path: Path):
    rate = 24000
    dialogue = _const(tmp_path / "d.wav", 1.0, 30000, rate)
    bed = _const(tmp_path / "b.wav", 1.0, 30000, rate)
    out = m.mix_final(dialogue, bed, out_path := tmp_path / "mx.wav", [(0, 1000)])
    _ = out_path
    pcm, _ = m.read_wav(out)
    assert max(abs(s) for s in m._unpack(pcm)) <= 32767


def test_mix_final_resamples_bed(tmp_path: Path):
    dialogue = _const(tmp_path / "d.wav", 1.0, 1000, 24000)
    bed = _const(tmp_path / "b.wav", 1.0, 1000, 16000)
    out = m.mix_final(dialogue, bed, tmp_path / "mx.wav", [(0, 500)])
    pcm, rate = m.read_wav(out)
    assert rate == 24000
    assert m.wav_duration_ms(out) == pytest.approx(1000, abs=10)


def test_normalize_and_limit():
    assert m.peak(m.normalize_and_limit([1000, -2000], target_peak=30000)) == 30000
    assert m.normalize_and_limit([0, 0]) == [0, 0]
    assert max(abs(s) for s in m.normalize_and_limit([30000, 30000])) <= 32767
    with pytest.raises(ValueError):
        m.normalize_and_limit([1], target_peak=0)


def test_speech_windows_covers_source_when_dubbed_is_shorter():
    # Segment 1: source 0 to 4000ms. Dubbed audio finishes at 2000ms.
    # The ducking window must NOT end at 2000ms; it must cover at least 4000ms + tail buffer!
    seg = DubbingSegment(
        id="S0001",
        start_ms=1000,
        end_ms=5000,
        speaker_id="spk_1",
        source_text="source long sentence",
        target_text="dubbed short",
    )
    p = DubbingProject(project_id="p1", source_media="in.mp4", segments=[seg])
    windows = m.speech_windows_ms(p, fitted_durations_ms={"S0001": 2000}, tail_padding_ms=150)
    assert len(windows) == 1
    start, end = windows[0]
    assert start == 1000
    # Must cover at least source end_ms (5000) + 150 = 5150, not start + 2000 (3000)
    assert end == 5150


def test_speech_windows_merges_close_gaps():
    # Segments with a short 200ms gap (< default 350ms merge_gap_ms)
    seg1 = DubbingSegment(id="S1", start_ms=0, end_ms=2000, speaker_id="spk_1", source_text="s1")
    seg2 = DubbingSegment(id="S2", start_ms=2200, end_ms=4000, speaker_id="spk_1", source_text="s2")
    p = DubbingProject(project_id="p1", source_media="in.mp4", segments=[seg1, seg2])
    windows = m.speech_windows_ms(p, tail_padding_ms=100, merge_gap_ms=350)
    # They should be merged into one single continuous window
    assert len(windows) == 1
    assert windows[0][0] == 0
    assert windows[0][1] == 4100


def test_ducking_envelope_allows_zero_gain_mute():
    env = m.ducking_envelope(100, [(20, 80)], duck_gain=0.0, attack_samples=0, release_samples=0)
    assert env[0] == 1.0
    assert env[19] == 1.0
    assert all(env[i] == 0.0 for i in range(20, 80))
    assert env[80] == 1.0


def test_mix_final_with_mute_speech(tmp_path: Path):
    rate = 24000
    dialogue = _const(tmp_path / "d.wav", 1.0, 5000, rate)
    bed = _const(tmp_path / "b.wav", 1.0, 5000, rate)
    out = m.mix_final(
        dialogue, bed, tmp_path / "mx.wav", [(0, 1000)], mute_speech=True, attack_ms=0, release_ms=0, target_peak=5000
    )
    pcm, _ = m.read_wav(out)
    # Inside speech (duck_gain == 0.0), bed is 0 and only dialogue (5000) contributes
    samples = m._unpack(pcm)
    assert all(abs(s - 5000) < 10 for s in samples[:100])


def test_speech_windows_head_padding():
    seg = DubbingSegment(id="S1", start_ms=500, end_ms=2000, speaker_id="spk_1", source_text="s1")
    p = DubbingProject(project_id="p1", source_media="in.mp4", segments=[seg])
    windows = m.speech_windows_ms(p, head_padding_ms=150, tail_padding_ms=100)
    assert len(windows) == 1
    assert windows[0][0] == 350
    assert windows[0][1] == 2100

    # Start near 0 clamped at 0
    seg0 = DubbingSegment(id="S0", start_ms=50, end_ms=1000, speaker_id="spk_1", source_text="s0")
    p0 = DubbingProject(project_id="p0", source_media="in.mp4", segments=[seg0])
    windows0 = m.speech_windows_ms(p0, head_padding_ms=150)
    assert windows0[0][0] == 0


def test_ducking_envelope_immediate_ducking_at_start():
    # When speech starts at 0, attack ramp must not leak original bed
    env = m.ducking_envelope(100, [(0, 50)], duck_gain=0.1, attack_samples=20, release_samples=10)
    assert env[0] == pytest.approx(0.1)
    assert env[49] == pytest.approx(0.1)


def test_mix_final_dialogue_boost(tmp_path: Path):
    rate = 24000
    # Dialogue 1.0s at 2000, bed 2.0s at 10000 (speech window 0 to 1000ms, bed ducked to -60dB)
    dialogue = _const(tmp_path / "d.wav", 1.0, 2000, rate)
    bed = _const(tmp_path / "b.wav", 2.0, 10000, rate)
    # Target peak is 10000 matching bed peak -> normalization gain is exactly 1.0
    # +6.02 dB is ~2.0x gain -> 2000 * 2.0 = ~4000
    out = m.mix_final(
        dialogue,
        bed,
        tmp_path / "boosted.wav",
        [(0, 1000)],
        dialogue_db=6.02,
        bed_db=-60.0,
        target_peak=10000,
        attack_ms=0,
        release_ms=0,
    )
    pcm, _ = m.read_wav(out)
    samples = m._unpack(pcm)
    assert samples[0] == pytest.approx(4000, abs=50)
