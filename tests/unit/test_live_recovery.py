"""Unit tests for Live API chunking, checkpoint recovery, cancel safety, and drift."""

from __future__ import annotations

import json
import wave
from pathlib import Path
from typing import Any

import pytest

from app.gemini import GeminiTranslator, split_wav_silence_boundaries
from app.models import TranslationStats
from app.util.process_manager import CancellationToken, JobCancelledError, current_cancel_token


def _make_pcm_wav(path: Path, *, duration_s: float, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = int(duration_s * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


class TestLiveChunking:
    def test_splits_long_recording_exceeding_15_minutes(self, tmp_path: Path) -> None:
        # 16 minutes of silence-friendly 16kHz mono s16 PCM (~30MB? No, keep fast: test with small max_chunk_seconds)
        # Verify the proportional chunk count > 2 for a 16-minute window using max_chunk_seconds=480.0
        wav_path = _make_pcm_wav(tmp_path / "long.wav", duration_s=16.0, rate=100)
        # Scale test: 16s with max_chunk_seconds=6.0 mirrors 16min with max_chunk_seconds=360s (<= 480s)
        spans = split_wav_silence_boundaries(wav_path, max_chunk_seconds=6.0)
        assert len(spans) >= 3
        assert spans[0][0] == 0
        assert spans[-1][1] == 16000
        for a, b in zip(spans, spans[1:]):
            assert a[1] == b[0]


class TestLiveCheckpointRecovery:
    @pytest.mark.asyncio
    async def test_resume_skips_completed_chunk_and_falls_back_on_error(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=6.0, rate=16000)
        output_wav = tmp_path / "out.wav"
        ckpt_dir = tmp_path / "ckpts"

        calls: list[tuple[str, int]] = []

        class _FakeTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                model = model_override or self.model_name
                data = bytearray()
                async for ch in pcm_chunks:
                    data.extend(ch)
                calls.append((model, len(data)))
                if model == "gemini-4-live-translate":
                    raise RuntimeError("simulated drop")
                # Emit 24kHz mono s16 PCM matching ~2s (96000 bytes)
                output_sink.write(b"\x01\x00" * 48000)
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=len(data),
                    output_bytes=96000,
                    session_duration_seconds=0.1,
                )

        tr = _FakeTranslator(
            api_key="test-key",
            model_name="gemini-4-live-translate",
            fallback_models=["gemini-3.5-live-translate-preview"],
            target_language="fa",
        )

        # First run: translates all 3 chunks with fallback after primary fails.
        meta1 = await tr.translate_wav_chunked(
            input_wav,
            output_wav,
            checkpoint_dir=ckpt_dir,
            max_chunk_seconds=2.5,
        )
        assert output_wav.is_file()
        assert meta1["sample_rate"] == 24000
        assert meta1["model_used"] == "gemini-3.5-live-translate-preview"
        assert len(meta1["chunks"]) == 3
        first_call_count = len(calls)
        assert first_call_count >= 3

        # Confirm sidecars exist.
        assert (ckpt_dir / "live-chunk-000.json").is_file()
        saved0 = json.loads((ckpt_dir / "live-chunk-000.json").read_text(encoding="utf-8"))
        assert saved0["model_used"] == "gemini-3.5-live-translate-preview"

        # Second run (resume): all chunks already checkpointed -> 0 new API calls!
        calls.clear()
        meta2 = await tr.translate_wav_chunked(
            input_wav,
            output_wav,
            checkpoint_dir=ckpt_dir,
            max_chunk_seconds=2.5,
        )
        assert calls == []
        assert len(meta2["chunks"]) == 3

    @pytest.mark.asyncio
    async def test_cancel_token_stops_chunked_translation(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=4.0, rate=16000)
        output_wav = tmp_path / "out.wav"
        tr = GeminiTranslator(api_key="test-key")
        token = CancellationToken()
        token.cancel()
        tok = current_cancel_token.set(token)
        try:
            with pytest.raises(JobCancelledError):
                await tr.translate_wav_chunked(input_wav, output_wav, max_chunk_seconds=2.0)
        finally:
            current_cancel_token.reset(tok)

    @pytest.mark.asyncio
    async def test_drift_warning_emitted_above_threshold(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=2.0, rate=16000)
        output_wav = tmp_path / "out.wav"

        class _SlowTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                async for _ in pcm_chunks:
                    pass
                # 4.0s output vs 2.0s input -> +100% drift
                output_sink.write(b"\x01\x00" * (24000 * 4))
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=64000,
                    output_bytes=24000 * 8,
                    session_duration_seconds=0.1,
                )

        tr = _SlowTranslator(api_key="test-key")
        meta = await tr.translate_wav_chunked(input_wav, output_wav, max_chunk_seconds=10.0)
        assert meta["total_drift_ms"] > 1500
        assert len(meta["drift_warnings"]) == 1

    @pytest.mark.asyncio
    async def test_changing_voice_or_context_invalidates_checkpoint(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=2.0, rate=16000)
        output_wav = tmp_path / "out.wav"
        ckpt_dir = tmp_path / "ckpts"
        calls: list[str] = []

        class _CountingTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                async for _ in pcm_chunks:
                    pass
                calls.append(self.voice_name or "mirror")
                output_sink.write(b"\x01\x00" * 24000)
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=64000,
                    output_bytes=48000,
                    session_duration_seconds=0.1,
                )

        tr1 = _CountingTranslator(api_key="test-key", voice_name="Kore", system_instruction="ctx-a")
        await tr1.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert len(calls) == 1

        # Same voice/context/input -> reused (still 1 call).
        await tr1.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert len(calls) == 1

        # Different voice -> invalidates checkpoint (2 calls).
        tr2 = _CountingTranslator(api_key="test-key", voice_name="Charon", system_instruction="ctx-a")
        await tr2.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert len(calls) == 2

        # Different context -> invalidates checkpoint (3 calls).
        tr3 = _CountingTranslator(api_key="test-key", voice_name="Charon", system_instruction="ctx-b")
        await tr3.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert len(calls) == 3

    @pytest.mark.asyncio
    async def test_chunks_placed_at_input_start_ms_offset(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=6.0, rate=16000)
        output_wav = tmp_path / "out.wav"

        class _ShortChunkTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                async for _ in pcm_chunks:
                    pass
                # Each chunk produces only 0.5s output for a ~2s input slot.
                output_sink.write(b"\x01\x00" * 12000)
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=64000,
                    output_bytes=24000,
                    session_duration_seconds=0.1,
                )

        tr = _ShortChunkTranslator(api_key="test-key")
        meta = await tr.translate_wav_chunked(input_wav, output_wav, max_chunk_seconds=2.5)
        assert len(meta["chunks"]) == 3
        with wave.open(str(output_wav), "rb") as wf:
            # Final duration must extend at least past the last chunk's input_start_ms (plus 0.5s).
            last_start_s = meta["chunks"][-1]["input_start_ms"] / 1000.0
            actual_s = wf.getnframes() / wf.getframerate()
            assert actual_s >= last_start_s + 0.45

    @pytest.mark.asyncio
    async def test_chunk_overrun_preserves_all_audio_and_warns(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=6.0, rate=16000)
        output_wav = tmp_path / "out.wav"
        per_chunk_samples = 24000 * 3  # 3.0s output for a ~2.0s input slot -> overruns next slot

        class _OverrunTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                async for _ in pcm_chunks:
                    pass
                output_sink.write(b"\x01\x00" * per_chunk_samples)
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=64000,
                    output_bytes=per_chunk_samples * 2,
                    session_duration_seconds=0.1,
                )

        tr = _OverrunTranslator(api_key="test-key")
        meta = await tr.translate_wav_chunked(input_wav, output_wav, max_chunk_seconds=2.5)
        assert len(meta["chunks"]) == 3
        with wave.open(str(output_wav), "rb") as wf:
            # Zero samples dropped or overwritten: total frames == sum of all chunk outputs.
            assert wf.getnframes() == per_chunk_samples * len(meta["chunks"])
        assert any("starts " in w and "late" in w for w in meta["drift_warnings"])
