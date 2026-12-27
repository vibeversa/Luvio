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


class TestFinalUtteranceRecovery:
    def test_trailing_source_silence_default_is_zero(self) -> None:
        import inspect

        sig = inspect.signature(GeminiTranslator.translate_wav_chunked)
        assert sig.parameters["trailing_source_silence_ms"].default == 0

    def test_deduplicate_overlap_removes_repeated_persian_prefix(self) -> None:
        from app.orchestration.live_recovery import deduplicate_overlap

        existing = "این همونیه که توی یادگیریت بزرگترین درسه."
        candidate = "بزرگترین درسه. هیچ‌وقت به هیچ‌کس اعتماد نکن!"
        assert deduplicate_overlap(existing, candidate) == "هیچ‌وقت به هیچ‌کس اعتماد نکن!"
        assert deduplicate_overlap(existing, "به هیچ‌کس اعتماد نکن!") == "به هیچ‌کس اعتماد نکن!"

    def test_detect_speech_gaps_flags_gap_during_continuous_source(self, tmp_path: Path) -> None:
        import struct

        from app.orchestration.live_recovery import detect_speech_gaps

        def _write_tone(path: Path, segments_ms: list[tuple[int, int]], total_ms: int, rate: int = 16000) -> None:
            n = int(total_ms * rate / 1000)
            samples = [0] * n
            for a_ms, b_ms in segments_ms:
                a = max(0, int(a_ms * rate / 1000))
                b = min(n, int(b_ms * rate / 1000))
                for i in range(a, b):
                    samples[i] = 5000 if (i // 20) % 2 == 0 else -5000
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                wf.writeframes(struct.pack(f"<{n}h", *samples))

        src = tmp_path / "src.wav"
        tgt = tmp_path / "tgt.wav"
        _write_tone(src, [(0, 4000)], 4000)
        _write_tone(tgt, [(0, 1000), (2200, 4000)], 4000)
        report = detect_speech_gaps(src, tgt, min_gap_ms=500)
        assert len(report["gaps"]) == 1
        assert report["gaps"][0]["likely_streaming_gap"] is True
        assert report["gaps"][0]["source_speaking_ratio"] >= 0.9

    @pytest.mark.asyncio
    async def test_complete_final_utterance_is_not_regenerated(self, tmp_path: Path) -> None:
        from app.domain.models import VoiceProfile, WordTimestamp
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=4.0, rate=16000)
        live = _make_pcm_wav(tmp_path / "live.wav", duration_s=4.0, rate=24000)
        before_bytes = live.read_bytes()

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [WordTimestamp(word="決して誰も信頼するな", start_ms=2000, end_ms=3800, speaker="spk_1")]

        class _FailTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                raise AssertionError("TTS must NOT be called when final utterance is already complete")

        res = await recover_final_utterance(
            source_audio=src,
            live_audio=live,
            work_dir=tmp_path / "rec",
            source_transcriber=_FakeSTT(),
            live_tts_provider=_FailTTS(),
            key_pool=ApiKeyPool.ensure("test-key"),
            voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
            live_input_transcript="決して誰も信頼するな",
            live_output_transcript="به هیچ‌کس اعتماد نکن!",
            source_duration_ms=4000,
            assess_fn=lambda *a, **kw: {
                "complete": True,
                "missing_source_text": "",
                "suggested_target_text": "",
                "reason": "already present",
                "model_used": "gemini-3.5-flash-lite",
            },
        )
        assert res["status"] == "already_complete"
        assert live.read_bytes() == before_bytes

    @pytest.mark.asyncio
    async def test_incomplete_final_utterance_recovers_negation_without_duplicates(self, tmp_path: Path) -> None:
        import struct

        from app.domain.models import VoiceProfile, WordTimestamp
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=5.0, rate=16000)
        live = tmp_path / "live.wav"
        # 2.0s of audible speech followed by 3.0s of silence (total 5.0s)
        rate = 24000
        n = rate * 5
        samples = [4000 if (i // 20) % 2 == 0 else -4000 for i in range(rate * 2)] + [0] * (rate * 3)
        with wave.open(str(live), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(f"<{n}h", *samples))

        seen_targets: list[str] = []

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [
                    WordTimestamp(word="最大の教訓だ", start_ms=0, end_ms=1800, speaker="spk_1"),
                    WordTimestamp(word="決して誰も信頼するな", start_ms=2000, end_ms=4500, speaker="spk_1"),
                ]

        class _FakeLiveTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                assert voice.voice_name == "Kore"
                seen_targets.append(segments[0].target_text)
                rec_n = rate  # 1.0s of audio
                rec_samples = [3000 if (i // 20) % 2 == 0 else -3000 for i in range(rec_n)]
                with wave.open(str(out_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(rate)
                    wf.writeframes(struct.pack(f"<{rec_n}h", *rec_samples))
                return out_path

        res = await recover_final_utterance(
            source_audio=src,
            live_audio=live,
            work_dir=tmp_path / "rec",
            source_transcriber=_FakeSTT(),
            live_tts_provider=_FakeLiveTTS(),
            key_pool=ApiKeyPool.ensure("test-key"),
            voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
            live_input_transcript="最大の教訓だ 決して誰も",
            live_output_transcript="این بزرگترین درسه.",
            source_duration_ms=5000,
            assess_fn=lambda *a, **kw: {
                "complete": False,
                "missing_source_text": "決して誰も信頼するな",
                "suggested_target_text": "بزرگترین درسه. به هیچ‌کس اعتماد نکن!",
                "reason": "missing final negation sentence",
                "model_used": "gemini-3.5-flash-lite",
            },
        )
        assert res["status"] == "recovered"
        assert seen_targets == ["به هیچ‌کس اعتماد نکن!"]
        assert res["recovered_target_text"] == "به هیچ‌کس اعتماد نکن!"
        assert res["splice"]["place_ms"] >= 2000

    @pytest.mark.asyncio
    async def test_incomplete_final_utterance_with_empty_recovery_raises(self, tmp_path: Path) -> None:
        from app.domain.models import VoiceProfile, WordTimestamp
        from app.errors import OutputError
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=3.0, rate=16000)
        live = _make_pcm_wav(tmp_path / "live.wav", duration_s=3.0, rate=24000)

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [WordTimestamp(word="決して誰も信頼するな", start_ms=1000, end_ms=2800, speaker="spk_1")]

        class _UnusedTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                raise AssertionError("should not synthesize empty text")

        with pytest.raises(OutputError, match="incomplete"):
            await recover_final_utterance(
                source_audio=src,
                live_audio=live,
                work_dir=tmp_path / "rec",
                source_transcriber=_FakeSTT(),
                live_tts_provider=_UnusedTTS(),
                key_pool=ApiKeyPool.ensure("test-key"),
                voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
                live_input_transcript="決して誰も",
                live_output_transcript="این بزرگترین درسه.",
                source_duration_ms=3000,
                assess_fn=lambda *a, **kw: {
                    "complete": False,
                    "missing_source_text": "決して誰も信頼するな",
                    "suggested_target_text": "",
                    "reason": "missing final sentence",
                    "model_used": "gemini-3.5-flash-lite",
                },
            )

    @pytest.mark.asyncio
    async def test_chunk_sidecar_persists_and_reloads_transcripts(self, tmp_path: Path) -> None:
        input_wav = _make_pcm_wav(tmp_path / "in.wav", duration_s=2.0, rate=16000)
        output_wav = tmp_path / "out.wav"
        ckpt_dir = tmp_path / "ckpts"

        class _TranscriptTranslator(GeminiTranslator):
            async def translate_stream(
                self,
                pcm_chunks: Any,
                output_sink: Any,
                *,
                model_override: str | None = None,
            ) -> TranslationStats:
                async for _ in pcm_chunks:
                    pass
                self.last_input_transcript = "決して 誰 も"
                self.last_output_transcript = "این بزرگترین درسه."
                output_sink.write(b"\x01\x00" * 24000)
                return TranslationStats(
                    chunks_sent=1,
                    chunks_received=1,
                    input_bytes=64000,
                    output_bytes=48000,
                    session_duration_seconds=0.1,
                )

        tr = _TranscriptTranslator(api_key="test-key")
        meta1 = await tr.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert meta1["input_transcript"] == "決して 誰 も"
        assert meta1["output_transcript"] == "این بزرگترین درسه."

        # Resume reloads transcripts from checkpoint sidecar.
        meta2 = await tr.translate_wav_chunked(input_wav, output_wav, checkpoint_dir=ckpt_dir, max_chunk_seconds=10.0)
        assert meta2["input_transcript"] == "決して 誰 も"
        assert meta2["output_transcript"] == "این بزرگترین درسه."

    @pytest.mark.asyncio
    async def test_incomplete_prior_clause_and_final_sentence_both_recovered(self, tmp_path: Path) -> None:
        import struct

        from app.domain.models import VoiceProfile, WordTimestamp
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=6.0, rate=16000)
        live = tmp_path / "live.wav"
        rate = 24000
        # 1.0s speech + 2.0s dead silence + 1.5s speech + 1.5s dead silence (total 6.0s)
        tone_1s = [4000 if (i // 20) % 2 == 0 else -4000 for i in range(rate)]
        tone_15s = [4000 if (i // 20) % 2 == 0 else -4000 for i in range(int(rate * 1.5))]
        samples = tone_1s + [0] * (rate * 2) + tone_15s + [0] * int(rate * 1.5)
        with wave.open(str(live), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))

        seen_targets: list[str] = []

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [
                    WordTimestamp(word="最大の教訓だ", start_ms=2500, end_ms=4200, speaker="spk_1"),
                    WordTimestamp(word="決して誰も信頼するな", start_ms=4300, end_ms=5800, speaker="spk_1"),
                ]

        class _FakeLiveTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                seen_targets.append(segments[0].target_text)
                rec_samples = [3000 if (i // 20) % 2 == 0 else -3000 for i in range(int(rate * 1.8))]
                with wave.open(str(out_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(rate)
                    wf.writeframes(struct.pack(f"<{len(rec_samples)}h", *rec_samples))
                return out_path

        res = await recover_final_utterance(
            source_audio=src,
            live_audio=live,
            work_dir=tmp_path / "rec",
            source_transcriber=_FakeSTT(),
            live_tts_provider=_FakeLiveTTS(),
            key_pool=ApiKeyPool.ensure("test-key"),
            voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
            live_input_transcript="最大の教訓だ 決して誰も",
            live_output_transcript="این بزرگ‌ترین درسیه که توی این مسیر",
            source_duration_ms=6000,
            assess_fn=lambda *a, **kw: {
                "complete": False,
                "incomplete_prior_clause": True,
                "missing_items": ["S0009 closing verb", "S0010 final negated sentence"],
                "missing_source_text": "学ぶ中で最大の教訓だ。決して誰も信頼するな。",
                "suggested_target_text": "توی این مسیر می‌گیری. به هیچ‌کس اعتماد نکن.",
                "reason": "prior clause missing closing verb and final sentence dropped",
                "model_used": "gemini-3.5-flash-lite",
            },
        )
        assert res["status"] == "recovered"
        assert res["incomplete_prior_clause"] is True
        assert len(res["missing_items"]) == 2
        # Duplicate prefix "توی این مسیر" must be removed while keeping verb + negated ending.
        assert seen_targets == ["می‌گیری. به هیچ‌کس اعتماد نکن."]
        assert res["splice"]["original_live_atempo"] == 1.0
        assert res["splice"]["max_existing_speech_displacement_ms"] == 0
        assert res["splice"]["silence_tightened_ms"] == 0
        # Recovery finishes past 6.0s when earlier speech is preserved unshifted -> conflict reported honestly.
        assert res["splice"]["timing_conflict"] is True
        assert res["splice"]["timing_conflict_ms"] > 0

    def test_splice_never_globally_time_stretches_original_live_audio(self, tmp_path: Path) -> None:
        import struct

        from app.orchestration.live_recovery import splice_recovered_audio

        rate = 24000
        # 2.0s speech + 1.8s silence + 1.2s speech (total 5.0s)
        t_a = [5000 if (i // 20) % 2 == 0 else -5000 for i in range(rate * 2)]
        t_b = [5000 if (i // 20) % 2 == 0 else -5000 for i in range(int(rate * 1.2))]
        base_samples = t_a + [0] * int(rate * 1.8) + t_b
        base = tmp_path / "base.wav"
        with wave.open(str(base), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(f"<{len(base_samples)}h", *base_samples))

        rec = tmp_path / "rec.wav"
        rec_samples = [4000 if (i // 20) % 2 == 0 else -4000 for i in range(int(rate * 1.0))]
        with wave.open(str(rec), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(f"<{len(rec_samples)}h", *rec_samples))

        out = tmp_path / "out.wav"
        info = splice_recovered_audio(
            base,
            rec,
            place_ms=5000,
            source_duration_ms=5000,
            out_wav=out,
            ffmpeg_path=None,
        )
        assert info["original_live_atempo"] == 1.0
        assert info["recovered_atempo"] == 1.0
        assert info["max_existing_speech_displacement_ms"] == 0
        assert info["silence_tightened_ms"] == 0
        assert info["fits_within_source"] is False
        assert info["timing_conflict"] is True
        assert info["timing_conflict_ms"] >= 900

        # ALL original Live samples (including t_a, silence, and t_b) must be byte-for-byte unchanged!
        with wave.open(str(out), "rb") as wf:
            out_prefix = wf.readframes(len(base_samples))
        assert out_prefix == struct.pack(f"<{len(base_samples)}h", *base_samples)


class TestBestEffortFinalizationV4:
    @pytest.mark.asyncio
    async def test_best_effort_empty_recovery_keeps_original_live_audio(self, tmp_path: Path) -> None:
        from app.domain.models import VoiceProfile, WordTimestamp
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=4.0, rate=16000)
        live = _make_pcm_wav(tmp_path / "live.wav", duration_s=4.0, rate=24000)
        before_bytes = live.read_bytes()

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [WordTimestamp(word="決して誰も信頼するな", start_ms=1500, end_ms=3800, speaker="spk_1")]

        class _UnusedTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                raise AssertionError("should not synthesize empty recovery text")

        res = await recover_final_utterance(
            source_audio=src,
            live_audio=live,
            work_dir=tmp_path / "rec",
            source_transcriber=_FakeSTT(),
            live_tts_provider=_UnusedTTS(),
            key_pool=ApiKeyPool.ensure("test-key"),
            voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
            live_input_transcript="決して",
            live_output_transcript="این بزرگترین درسه.",
            source_duration_ms=4000,
            best_effort=True,
            assess_fn=lambda *a, **kw: {
                "complete": False,
                "missing_source_text": "決して誰も信頼するな",
                "suggested_target_text": "",
                "reason": "missing final negated sentence",
                "model_used": "gemini-3.5-flash-lite",
            },
        )
        assert res["status"] == "best_effort_unrecovered"
        assert res["negation_present_in_missing_source"] is True
        assert res["negation_preserved"] is False
        assert res["omitted_or_condensed_content"] == ["決して誰も信頼するな"]
        assert res["warnings"]
        assert live.read_bytes() == before_bytes

    @pytest.mark.asyncio
    async def test_best_effort_runaway_tts_keeps_original_live_audio(self, tmp_path: Path) -> None:
        from app.domain.models import VoiceProfile, WordTimestamp
        from app.keys import ApiKeyPool
        from app.orchestration.live_recovery import recover_final_utterance

        src = _make_pcm_wav(tmp_path / "src.wav", duration_s=4.0, rate=16000)
        live = _make_pcm_wav(tmp_path / "live.wav", duration_s=4.0, rate=24000)
        before_bytes = live.read_bytes()

        class _FakeSTT:
            async def transcribe(self, path: Path, language: str | None = None) -> list[WordTimestamp]:
                return [WordTimestamp(word="決して誰も信頼するな", start_ms=1500, end_ms=3800, speaker="spk_1")]

        class _RunawayTTS:
            model_used = "gemini-4-live"

            async def synthesize_chunk(self, segments: Any, voice: Any, out_path: Path) -> Path:
                # 12 seconds for a 4-word sentence -> rejected by runaway guard
                return _make_pcm_wav(out_path, duration_s=12.0, rate=24000)

        res = await recover_final_utterance(
            source_audio=src,
            live_audio=live,
            work_dir=tmp_path / "rec",
            source_transcriber=_FakeSTT(),
            live_tts_provider=_RunawayTTS(),
            key_pool=ApiKeyPool.ensure("test-key"),
            voice=VoiceProfile(
                id="fa-female-01",
                model="gemini-4-live",
                voice_name="Kore",
                audio_profile="",
                scene="",
                director_notes="",
            ),
            live_input_transcript="決して",
            live_output_transcript="این بزرگترین درسه.",
            source_duration_ms=4000,
            best_effort=True,
            assess_fn=lambda *a, **kw: {
                "complete": False,
                "missing_source_text": "決して誰も信頼するな",
                "suggested_target_text": "به هیچ‌کس اعتماد نکن.",
                "reason": "missing final negated sentence",
                "model_used": "gemini-3.5-flash-lite",
            },
        )
        assert res["status"] == "best_effort_unrecovered"
        assert res["warnings"]
        assert "runaway" in res["warnings"][0].lower()
        assert live.read_bytes() == before_bytes

    def test_finalization_report_separates_deliverable_from_quality_warnings(self) -> None:
        from app.orchestration.live_recovery import (
            STATUS_SUCCESS,
            STATUS_SUCCESS_WITH_WARNINGS,
            build_finalization_report,
        )

        # Case 1: Overflow + streaming gap -> deliverable=True, quality_passed=False, SUCCESS_WITH_WARNINGS
        warn_rep = build_finalization_report(
            status=STATUS_SUCCESS,
            deliverable=True,
            source_duration_ms=38857,
            final_audio_duration_ms=41018,
            final_video_duration_ms=41050,
            mixed_audio_valid=True,
            video_stream_present=True,
            audio_stream_present=True,
            mux_succeeded=True,
            strict_sync_issues=["duration mismatch: final=41.05s source=38.86s"],
            deliverability_issues=[],
            duration_tolerance_s=1.0,
            recovery_report={
                "status": "recovered",
                "negation_preserved": True,
                "omitted_or_condensed_content": [],
                "warnings": ["recovery extends 2161ms past source end"],
                "splice": {
                    "effective_place_ms": 39000,
                    "recovered_duration_ms": 2018,
                    "original_live_atempo": 1.0,
                    "recovered_atempo": 1.0,
                    "max_existing_speech_displacement_ms": 0,
                    "timing_conflict": True,
                    "timing_conflict_ms": 2161,
                },
            },
            raw_gap_report={"gap_count": 7, "gaps": [{"likely_streaming_gap": True}]},
            final_gap_report={"gap_count": 7, "gaps": [{"likely_streaming_gap": True}]},
            allow_video_pad=True,
        )
        assert warn_rep["deliverable"] is True
        assert warn_rep["quality_passed"] is False
        assert warn_rep["status"] == STATUS_SUCCESS_WITH_WARNINGS
        assert warn_rep["strict_sync_validation"]["passed"] is False
        assert warn_rep["deliverability_validation"]["passed"] is True
        assert warn_rep["technical_checks"]["video_tail_extended_ms"] == 2193
        assert warn_rep["quality_checks"]["original_live_atempo"] == 1.0
        assert warn_rep["quality_checks"]["atempo_within_limits"] is True
        assert warn_rep["quality_checks"]["lip_sync_risk"] == "high"
        assert warn_rep["quality_checks"]["human_listening_verified"] is False

        # Case 2: Clean media & timing -> deliverable=True, quality_passed=True, SUCCESS
        ok_rep = build_finalization_report(
            status=STATUS_SUCCESS,
            deliverable=True,
            source_duration_ms=38857,
            final_audio_duration_ms=38857,
            final_video_duration_ms=38857,
            mixed_audio_valid=True,
            video_stream_present=True,
            audio_stream_present=True,
            mux_succeeded=True,
            strict_sync_issues=[],
            deliverability_issues=[],
            duration_tolerance_s=1.0,
            recovery_report={"status": "already_complete", "negation_preserved": True},
            raw_gap_report={"gap_count": 0, "gaps": []},
            final_gap_report={"gap_count": 0, "gaps": []},
        )
        assert ok_rep["deliverable"] is True
        assert ok_rep["quality_passed"] is True
        assert ok_rep["status"] == STATUS_SUCCESS

    def test_finalization_report_keeps_media_and_mux_failures_non_deliverable(self) -> None:
        from app.orchestration.live_recovery import (
            STATUS_FAILED_MEDIA_INTEGRITY,
            STATUS_FAILED_MUX,
            build_finalization_report,
        )

        mux_fail = build_finalization_report(
            status=STATUS_FAILED_MUX,
            deliverable=False,
            source_duration_ms=10000,
            final_audio_duration_ms=10000,
            final_video_duration_ms=0,
            mixed_audio_valid=True,
            video_stream_present=False,
            audio_stream_present=False,
            mux_succeeded=False,
            strict_sync_issues=[],
            deliverability_issues=["ffmpeg mux exited 1"],
            duration_tolerance_s=1.0,
        )
        assert mux_fail["deliverable"] is False
        assert mux_fail["status"] == STATUS_FAILED_MUX

        corrupt_fail = build_finalization_report(
            status=STATUS_FAILED_MEDIA_INTEGRITY,
            deliverable=False,
            source_duration_ms=10000,
            final_audio_duration_ms=10000,
            final_video_duration_ms=0,
            mixed_audio_valid=True,
            video_stream_present=False,
            audio_stream_present=True,
            mux_succeeded=True,
            strict_sync_issues=[],
            deliverability_issues=["missing video stream"],
            duration_tolerance_s=1.0,
        )
        assert corrupt_fail["deliverable"] is False
        assert corrupt_fail["status"] == STATUS_FAILED_MEDIA_INTEGRITY


class TestSourceGroundedRecoveryV5:
    def test_detect_transcript_disagreement_flags_v4_movie_night_ad(self) -> None:
        from app.orchestration.live_recovery import detect_transcript_disagreement

        src_tail = "これ が 君 が 学ぶ 中 で 最大 の 教訓 だ。 決して 誰 も 信頼 する な。"
        live_in = (
            "さあ、サイモン、目を閉じて3つ数えたらゆっくりと後ろに倒れてください。 1、2、3。 "
            "For a family movie night, you really can't go wrong with the classics. "
            "So grab some popcorn and throw on your"
        )
        res = detect_transcript_disagreement(src_tail, live_in, "برای یه شب فیلم خانوادگی")
        assert res["disagreement_detected"] is True
        assert len(res["hallucinated_input_spans"]) >= 1
        assert "family movie night" in res["hallucinated_input_spans"][0].lower()
        assert "[UNSUPPORTED_LIVE_HALLUCINATION_REMOVED]" in res["sanitized_live_input_transcript"]
        assert "popcorn" not in res["sanitized_live_input_transcript"].lower()

    def test_detect_transcript_disagreement_clean_for_japanese_only(self) -> None:
        from app.orchestration.live_recovery import detect_transcript_disagreement

        src_tail = "これ が 君 が 学ぶ 中 で 最大 の 教訓 だ。 決して 誰 も 信頼 する な。"
        live_in = "さて、今日は信頼の練習を行います。 1、2、3。"
        res = detect_transcript_disagreement(src_tail, live_in, "یک، دو، سه.")
        assert res["disagreement_detected"] is False
        assert res["hallucinated_input_spans"] == []

    def test_source_duration_finalization_reports_truncation_and_no_video_clone(self) -> None:
        from app.orchestration.live_recovery import (
            STATUS_SUCCESS,
            STATUS_SUCCESS_WITH_WARNINGS,
            build_finalization_report,
        )

        rep = build_finalization_report(
            status=STATUS_SUCCESS,
            deliverable=True,
            source_duration_ms=38857,
            pre_mux_audio_duration_ms=41018,
            final_audio_duration_ms=38857,
            final_video_duration_ms=38857,
            mixed_audio_valid=True,
            video_stream_present=True,
            audio_stream_present=True,
            mux_succeeded=True,
            strict_sync_issues=[],
            deliverability_issues=[],
            duration_tolerance_s=1.0,
            allow_video_pad=False,
            recovery_report={
                "status": "recovered",
                "hallucination_detected": True,
                "negation_preserved": True,
                "omitted_or_condensed_content": [],
            },
            raw_gap_report={"gap_count": 5, "gaps": []},
            final_gap_report={"gap_count": 5, "gaps": []},
        )
        assert rep["deliverable"] is True
        assert rep["quality_passed"] is False
        assert rep["status"] == STATUS_SUCCESS_WITH_WARNINGS
        assert rep["technical_checks"]["allow_video_pad"] is False
        assert rep["technical_checks"]["video_tail_extended_ms"] == 0
        assert rep["technical_checks"]["audio_truncated_at_source_end_ms"] == 2161
        assert rep["quality_checks"]["hallucination_detected"] is True
        assert any("trimmed by 2161ms" in w for w in rep["warnings"])

    def test_mux_video_and_audio_disables_tpad_when_allow_video_pad_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app import ffmpeg as ffmpeg_mod
        from app.models import MediaInfo

        vid = tmp_path / "in.mp4"
        aud = tmp_path / "in.wav"
        out = tmp_path / "out.mp4"
        vid.write_bytes(b"v")
        aud.write_bytes(b"a")

        def _fake_probe(p: Path) -> MediaInfo:
            if p == aud:
                return MediaInfo(duration_seconds=45.0, has_video=False, has_audio=True, audio_codec="pcm_s16le")
            return MediaInfo(
                duration_seconds=38.857,
                has_video=True,
                has_audio=True,
                video_codec="h264",
                audio_codec="aac",
            )

        captured: list[list[str]] = []

        def _fake_run(cmd: list[str]) -> None:
            captured.append(cmd)
            Path(cmd[-1]).write_bytes(b"mp4")

        monkeypatch.setattr(ffmpeg_mod, "probe_media", _fake_probe)
        monkeypatch.setattr(ffmpeg_mod, "_run_ffmpeg", _fake_run)

        ffmpeg_mod.mux_video_and_audio(
            Path("ffmpeg"), vid, aud, out, allow_video_pad=False
        )
        assert len(captured) == 1
        cmd = captured[0]
        assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy"
        assert "-shortest" in cmd
        assert not any("tpad=" in tok for tok in cmd)
