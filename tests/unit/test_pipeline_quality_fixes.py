"""Regression tests for sample01 pipeline quality & correctness fixes."""

from __future__ import annotations

import math
import shutil
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from app.domain.models import DubbingSegment
from app.gemini import GeminiTranslator
from app.media.mixing import (
    apply_fade_ms,
    fit_wav_to_duration,
    normalize_segment_rms,
    trim_pcm_silence,
    wav_duration_ms,
)
from app.models import TranslationStats
from app.tts.prompts import build_tts_text_only


def _tone_pcm(duration_s: float, rate: int = 24000, amp: int = 6000) -> bytes:
    n = int(duration_s * rate)
    samples = [int(amp * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _write_wav(path: Path, pcm: bytes, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return path


def _rms(pcm: bytes) -> float:
    cnt = len(pcm) // 2
    if cnt == 0:
        return 0.0
    samples = struct.unpack(f"<{cnt}h", pcm[: cnt * 2])
    return math.sqrt(sum(s * s for s in samples) / cnt)


def test_build_tts_text_only_excludes_english_metadata() -> None:
    seg = DubbingSegment(
        id="S0006",
        start_ms=29400,
        end_ms=30800,
        speaker_id="spk_1",
        source_text="1 2 3",
        target_text="یِک، دو، سِه!",
    )
    out = build_tts_text_only([seg])
    assert "AUDIO PROFILE" not in out
    assert "SCENE" not in out
    assert "DIRECTOR NOTES" not in out
    assert "PRONUNCIATION" not in out
    assert "UTTERANCES" not in out
    assert "S0006" not in out
    assert "یِک، دو، سِه!" in out


def test_trim_pcm_silence_trims_trailing_and_preserves_quiet_buffers() -> None:
    rate = 24000
    speech = _tone_pcm(1.0, rate=rate, amp=8000)
    silence = b"\x00\x00" * (rate * 3)  # 3.0s trailing silence
    trimmed = trim_pcm_silence(speech + silence, rate, threshold=200, leading=False, trailing=True, pad_ms=150)
    # 1.0s speech + 0.15s pad = 1.15s (much shorter than 4.0s)
    dur_s = len(trimmed) / (rate * 2)
    assert 1.10 <= dur_s <= 1.25

    # Synthetic all-quiet buffer (e.g., amplitude 1) must NOT be wiped to empty.
    quiet = b"\x01\x00" * 2400
    assert trim_pcm_silence(quiet, rate, threshold=200, leading=False, trailing=True, pad_ms=150) == quiet


def test_normalize_segment_rms_matches_loudness_without_clipping() -> None:
    quiet = _tone_pcm(0.5, amp=1500)
    loud = _tone_pcm(0.5, amp=20000)
    norm_q = normalize_segment_rms(quiet, target_rms_db=-17.0, max_gain_db=14.0)
    norm_l = normalize_segment_rms(loud, target_rms_db=-17.0, min_gain_db=-14.0)
    rq = _rms(norm_q)
    rl = _rms(norm_l)
    assert abs(20 * math.log10(rq / rl)) < 2.0
    # Peak ceiling respected.
    for buf in (norm_q, norm_l):
        samples = struct.unpack(f"<{len(buf) // 2}h", buf)
        assert max(abs(s) for s in samples) <= 29000

    # Near-silent buffer is untouched.
    sil = b"\x00\x00" * 1000
    assert normalize_segment_rms(sil) == sil


def test_apply_fade_ms_tapers_edges() -> None:
    pcm = _tone_pcm(0.2, rate=24000, amp=10000)
    faded = apply_fade_ms(pcm, 24000, fade_in_ms=10.0, fade_out_ms=15.0)
    samples = struct.unpack(f"<{len(faded) // 2}h", faded)
    assert samples[0] == 0
    assert samples[-1] == 0


def test_fit_wav_to_duration_applies_atempo_when_over_budget(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    src = _write_wav(tmp_path / "src.wav", _tone_pcm(4.0, rate=24000, amp=6000), rate=24000)
    dst = tmp_path / "dst.wav"
    _, ratio = fit_wav_to_duration(Path(ffmpeg), src, dst, target_duration_ms=3600, max_atempo=1.25)
    assert ratio == pytest.approx(4000 / 3600, rel=0.02)
    out_ms = wav_duration_ms(dst)
    assert abs(out_ms - 3600) <= 100


@pytest.mark.asyncio
async def test_live_translate_trims_trailing_silence_and_fits_duration(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not available")
    input_wav = _write_wav(tmp_path / "in.wav", _tone_pcm(4.0, rate=16000, amp=5000), rate=16000)
    output_wav = tmp_path / "out.wav"

    class _TrailingSilenceTranslator(GeminiTranslator):
        async def translate_stream(
            self,
            pcm_chunks: Any,
            output_sink: Any,
            *,
            model_override: str | None = None,
        ) -> TranslationStats:
            async for _ in pcm_chunks:
                pass
            # 4.2s speech + 3.0s trailing silence (7.2s raw vs 4.0s input)
            pcm = _tone_pcm(4.2, rate=24000, amp=7000) + (b"\x00\x00" * (24000 * 3))
            output_sink.write(pcm)
            return TranslationStats(
                chunks_sent=1,
                chunks_received=1,
                input_bytes=16000 * 4 * 2,
                output_bytes=len(pcm),
                session_duration_seconds=0.1,
            )

    tr = _TrailingSilenceTranslator(api_key="test-key", target_language="fa")
    meta = await tr.translate_wav_chunked(
        input_wav,
        output_wav,
        max_chunk_seconds=10.0,
        ffmpeg_path=Path(ffmpeg),
    )
    out_ms = wav_duration_ms(output_wav)
    # 4.2s + 0.15s tail = 4.35s, fitted to 4.0s -> ~4000ms (within 100ms!)
    assert abs(out_ms - 4000) <= 150
    assert abs(meta["total_drift_ms"]) <= 150


def test_build_segments_splits_sentence_end_with_internal_pause() -> None:
    from app.domain.models import WordTimestamp
    from app.transcription.segmentation import build_segments

    words = [
        WordTimestamp("はい、", 20400, 20700, "spk:0"),
        WordTimestamp("いい", 20900, 21000, "spk:0"),
        WordTimestamp("です", 21000, 21300, "spk:0"),
        WordTimestamp("よ。", 21300, 21500, "spk:0"),
        # 900ms pause between sentences
        WordTimestamp("さあ", 22400, 22700, "spk:0"),
        WordTimestamp("サイモン、", 22700, 23300, "spk:0"),
        WordTimestamp("倒れてください。", 23500, 27600, "spk:0"),
    ]
    segs = build_segments(words)
    assert len(segs) == 2
    assert segs[0].start_ms == 20400
    assert segs[0].end_ms == 21500
    assert segs[1].start_ms == 22400
    assert segs[1].end_ms == 27600


def test_live_translate_context_sets_spoken_persian_instruction() -> None:
    from app.gemini import DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION
    from app.orchestration.runner import default_studio_context
    from app.translation.prompts import SYSTEM_INSTRUCTIONS

    ctx = default_studio_context(
        api_key="test-key",
        input_path=Path("dummy.mp4"),
        ffmpeg_path=Path("ffmpeg"),
        pipeline_mode="live_translate",
        target_language="fa",
        context="auto",
    )
    assert ctx.live_translator is not None
    assert ctx.live_translator.system_instruction == DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION
    assert "محاوره‌ای" in DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION
    assert "چشماتو ببند" in SYSTEM_INSTRUCTIONS
    assert "انجام می‌دیم" in SYSTEM_INSTRUCTIONS


def test_extract_audio_parts_strips_trailing_riff_c2pa_metadata() -> None:
    """Reproduces the exact Regular crackling bug: trailing C2PA/SynthID chunk treated as PCM."""
    from types import SimpleNamespace

    from app.tts.providers.gemini_flash_tts import parse_response_audio

    rate = 24000
    clean_pcm = _tone_pcm(0.5, rate=rate, amp=6000) + (b"\x00\x00" * int(0.05 * rate))
    # Build a valid RIFF/WAVE payload followed by a trailing C2PA/SynthID metadata chunk.
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16)
    data_chunk = struct.pack("<4sI", b"data", len(clean_pcm)) + clean_pcm
    c2pa_payload = (
        b"c2pa.edited"
        b"http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
        b"Applied imperceptible SynthID watermark."
    )
    if len(c2pa_payload) % 2:
        c2pa_payload += b"\x00"
    c2pa_chunk = struct.pack("<4sI", b"JUMB", len(c2pa_payload)) + c2pa_payload
    riff_body = b"WAVE" + fmt_chunk + data_chunk + c2pa_chunk
    riff_bytes = struct.pack("<4sI", b"RIFF", len(riff_body)) + riff_body

    fake_response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=riff_bytes, mime_type="audio/wav"))]
                )
            )
        ]
    )
    extracted_pcm, extracted_rate = parse_response_audio(fake_response)
    assert extracted_rate == rate
    assert extracted_pcm == clean_pcm
    assert b"AlgorithmicMedia" not in extracted_pcm
    assert b"c2pa" not in extracted_pcm


def test_split_all_chunks_extends_active_tail_into_silence_without_crossing_next(tmp_path: Path) -> None:
    """Reproduces the Live Segmented abrupt speech termination bug from quantized end_ms."""
    from app.alignment.matcher import SegmentAudioTiming
    from app.media.segment_audio import split_all_chunks

    rate = 24000
    # Seg 1: active speech 0..1120ms, smooth decay 1120..1200ms, silence 1200..2200ms
    # Quantized alignment end_ms is 1000ms (cuts inside active speech!)
    seg1_active = _tone_pcm(1.05, rate=rate, amp=8000)
    decay_n = int(0.15 * rate)
    seg1_decay = struct.pack(
        f"<{decay_n}h",
        *[
            int(8000 * (1.0 - i / decay_n) * math.sin(2.0 * math.pi * 440.0 * i / rate))
            for i in range(decay_n)
        ],
    )
    gap_silence = b"\x00\x00" * int(1.0 * rate)  # 1000ms silence
    seg2_active = _tone_pcm(0.8, rate=rate, amp=8000)
    combined = seg1_active + seg1_decay + gap_silence + seg2_active
    chunk_wav = _write_wav(tmp_path / "chunk-001.wav", combined, rate=rate)

    timings = {
        "S0001": SegmentAudioTiming(segment_id="S0001", start_ms=0, end_ms=1000, confidence=1.0),
        "S0002": SegmentAudioTiming(segment_id="S0002", start_ms=2200, end_ms=3000, confidence=1.0),
    }
    out = split_all_chunks([(chunk_wav, ["S0001", "S0002"])], timings, tmp_path / "segments")

    s1_ms = wav_duration_ms(out["S0001"])
    # Must extend past the quantized 1000ms cut to include the decay tail,
    # while staying well before S0002 onset (2200ms).
    assert s1_ms >= 1180
    assert s1_ms <= 1450
    with wave.open(str(out["S0001"]), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    # Last 30ms must be silent decay, not mid-speech (-15dB) cutoff.
    tail_bytes = int(0.03 * rate) * 2
    assert _rms(raw[-tail_bytes:]) < 200.0


@pytest.mark.asyncio
async def test_live_translate_pads_input_trailing_silence_without_altering_metadata(tmp_path: Path) -> None:
    """Ensures Live Translate receives a trailing pause before audio_stream_end=True."""
    input_wav = _write_wav(tmp_path / "in.wav", _tone_pcm(2.0, rate=16000, amp=5000), rate=16000)
    output_wav = tmp_path / "out.wav"
    received_input_bytes = 0

    class _CountingTranslator(GeminiTranslator):
        async def translate_stream(
            self,
            pcm_chunks: Any,
            output_sink: Any,
            *,
            model_override: str | None = None,
        ) -> TranslationStats:
            nonlocal received_input_bytes
            async for chunk in pcm_chunks:
                received_input_bytes += len(chunk)
            pcm = _tone_pcm(2.0, rate=24000, amp=6000)
            output_sink.write(pcm)
            return TranslationStats(
                chunks_sent=1,
                chunks_received=1,
                input_bytes=received_input_bytes,
                output_bytes=len(pcm),
                session_duration_seconds=0.1,
            )

    tr = _CountingTranslator(api_key="test-key", target_language="fa")
    meta = await tr.translate_wav_chunked(
        input_wav,
        output_wav,
        max_chunk_seconds=10.0,
        trailing_source_silence_ms=2500,
    )
    # 2.0s audio + 2.5s trailing silence = 4.5s at 16kHz mono s16 (32000 B/s)
    assert received_input_bytes == int(4.5 * 32000)
    # Metadata must still reflect the true 2000ms source duration.
    assert meta["input_duration_ms"] == 2000
    assert meta["chunks"][0]["input_end_ms"] == 2000


def test_condense_payload_protects_negation_and_core_meaning() -> None:
    from app.translation.prompts import build_condense_payload

    payload = build_condense_payload(
        [
            {
                "id": "S0010",
                "source_text": "決して 誰 も 信頼 する な。",
                "target_text": "به هیچ‌کس اعتماد نکن.",
                "target_duration_ms": 1600,
                "target_ms": 2000,
            }
        ]
    )
    assert payload["rules"]["never_drop_negation_or_core_meaning"] is True
    assert "NEVER drop negation" in payload["instruction"]
