"""Unit tests for switching between a pool of GOOGLE_API_KEYs on 429 and model fallback."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError
from app.keys import ApiKeyPool
from app.transcription.providers.gemini_transcribe import GeminiTranscribeProvider
from app.translation.providers.gemini_flash import GeminiFlashTranslator
from app.translation.providers.gemini_flash_lite import GeminiFlashLiteRepair
from app.tts.providers.gemini_flash_tts import GeminiFlashTTSProvider


def test_translation_switches_key_on_429_same_model():
    """When Key 1 hits 429, translator switches to Key 2 on the same model."""
    pool = ApiKeyPool(["key-1", "key-2"])
    translator = GeminiFlashTranslator(
        api_key=pool,
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    calls: list[tuple[str, str]] = []

    def fake_generate_content(model, contents, config):
        # We find which client/key is active
        # We can record calls via the mock
        pass

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if api_key == "key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED / quota exceeded")
                resp = MagicMock()
                resp.text = '{"segments": [{"id": "S0001", "target": "سلام"}]}'
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        result = translator._call(payload)

        # Key 1 failed on gemini-3.8-flash, Key 2 was tried and succeeded on gemini-3.8-flash
        assert calls == [("gemini-3.8-flash", "key-1"), ("gemini-3.8-flash", "key-2")]
        assert translator.model_used == "gemini-3.8-flash"
        assert translator.model == "gemini-3.8-flash"
        assert pool.current_key == "key-2"
        assert result["segments"][0]["target"] == "سلام"
        assert "gemini-3.8-flash" not in translator.exhausted_models


def test_translation_all_keys_rate_limited_switches_to_alternative_model():
    """When all keys return 429 on primary model, translator falls back to alternative model."""
    pool = ApiKeyPool(["key-1", "key-2"])
    translator = GeminiFlashTranslator(
        api_key=pool,
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    calls: list[tuple[str, str]] = []

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if model == "gemini-3.8-flash":
                    raise Exception(f"429 RESOURCE_EXHAUSTED on {api_key}")
                resp = MagicMock()
                resp.text = '{"segments": [{"id": "S0001", "target": "سلام از ۳.۵"}]}'
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        result = translator._call(payload)

        # Both keys tried on gemini-3.8-flash, both failed 429
        # Then switched to gemini-3.5-flash and succeeded with the active key
        assert ("gemini-3.8-flash", "key-1") in calls
        assert ("gemini-3.8-flash", "key-2") in calls
        assert ("gemini-3.5-flash", "key-2") in calls
        assert translator.model_used == "gemini-3.5-flash"
        assert translator.model == "gemini-3.5-flash"
        assert "gemini-3.8-flash" in translator.exhausted_models
        assert result["segments"][0]["target"] == "سلام از ۳.۵"


def test_translation_subsequent_request_starts_with_active_key():
    """Subsequent requests in the session start directly with the working key."""
    pool = ApiKeyPool(["key-1", "key-2", "key-3"])
    translator = GeminiFlashTranslator(
        api_key=pool,
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    calls: list[tuple[str, str]] = []

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if api_key == "key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED")
                resp = MagicMock()
                resp.text = '{"segments": [{"id": "S0001", "target": "سلام"}]}'
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}

        # Call 1: key-1 fails with 429, key-2 succeeds
        translator._call(payload)
        assert calls == [("gemini-3.8-flash", "key-1"), ("gemini-3.8-flash", "key-2")]
        assert pool.current_key == "key-2"

        # Call 2: should start directly with key-2!
        calls.clear()
        translator._call(payload)
        assert calls == [("gemini-3.8-flash", "key-2")]


def test_translation_all_keys_and_all_models_rate_limited():
    """When all keys return 429 on all models, raises GeminiError."""
    pool = ApiKeyPool(["key-1", "key-2"])
    translator = GeminiFlashTranslator(
        api_key=pool,
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                raise Exception(f"429 RESOURCE_EXHAUSTED on {model} with {api_key}")

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        with pytest.raises(GeminiError, match="All translation models failed"):
            translator._call(payload)

        assert "gemini-3.8-flash" in translator.exhausted_models
        assert "gemini-3.5-flash" in translator.exhausted_models


def test_repair_switches_key_on_429():
    """Repair translator switches keys in pool when 429 occurs."""
    pool = ApiKeyPool(["rep-key-1", "rep-key-2"])
    repair = GeminiFlashLiteRepair(
        api_key=pool,
        model="gemini-3.5-flash-lite",
        fallback_models=["gemini-3.1-flash-lite"],
    )

    calls: list[tuple[str, str]] = []

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if api_key == "rep-key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED")
                resp = MagicMock()
                resp.text = '{"segments": [{"id": "S0001", "target": "ترمیم شده"}]}'
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        payload = {"segments": [{"id": "S0001", "target": "سلام"}]}
        res = repair._call(payload)
        assert calls == [("gemini-3.5-flash-lite", "rep-key-1"), ("gemini-3.5-flash-lite", "rep-key-2")]
        assert repair.model == "gemini-3.5-flash-lite"
        assert res["segments"][0]["target"] == "ترمیم شده"
        assert pool.current_key == "rep-key-2"


def test_tts_switches_key_on_429_same_model(tmp_path: Path):
    """TTS provider switches to next key on 429 without falling back if next key works."""
    out_file = tmp_path / "chunk-001.wav"
    pool = ApiKeyPool(["tts-key-1", "tts-key-2"])
    provider = GeminiFlashTTSProvider(
        api_key=pool,
        model="gemini-3.1-flash-tts-preview",
        fallback_models=["gemini-2.5-flash-preview-tts"],
    )
    voice = VoiceProfile(id="v1", model="m", voice_name="Kore", audio_profile="", scene="", director_notes="")
    seg = DubbingSegment(id="S0001", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="hi", target_text="سلام")

    calls: list[tuple[str, str]] = []

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if api_key == "tts-key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED")
                resp = MagicMock()
                part = MagicMock()
                part.inline_data.data = b"\x00\x00" * 480
                part.inline_data.mime_type = "audio/wav; rate=24000"
                cand = MagicMock()
                cand.content.parts = [part]
                resp.candidates = [cand]
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        out = provider._call([seg], voice, out_file)
        assert calls == [("gemini-3.1-flash-tts-preview", "tts-key-1"), ("gemini-3.1-flash-tts-preview", "tts-key-2")]
        assert provider.model == "gemini-3.1-flash-tts-preview"
        assert pool.current_key == "tts-key-2"
        assert out.exists()


@pytest.mark.asyncio
async def test_transcribe_switches_key_on_429_same_model(tmp_path: Path):
    """Transcription provider switches to next key on 429."""
    audio_file = tmp_path / "test.wav"
    audio_file.write_bytes(b"RIFFdummywav")

    pool = ApiKeyPool(["stt-key-1", "stt-key-2"])
    provider = GeminiTranscribeProvider(
        api_key=pool,
        model="gemini-3.5-transcribe",
        fallback_models=["gemini-2.5-flash"],
    )

    calls: list[tuple[str, str]] = []

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            def gen_content(model, contents, config):
                calls.append((model, api_key))
                if api_key == "stt-key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED")
                resp = MagicMock()
                w = MagicMock()
                w.word = "hello"
                w.start_offset = "0.0s"
                w.end_offset = "0.5s"
                t = MagicMock()
                t.speaker_label = "spk_1"
                t.words = [w]
                part = MagicMock()
                part.audio_transcription = t
                part.text = None
                cand = MagicMock()
                cand.content.parts = [part]
                resp.candidates = [cand]
                return resp

            client.models.generate_content = gen_content
            return client

        mock_client_cls.side_effect = client_side_effect

        words = await provider.transcribe(audio_file)
        assert calls == [("gemini-3.5-transcribe", "stt-key-1"), ("gemini-3.5-transcribe", "stt-key-2")]
        assert provider.model == "gemini-3.5-transcribe"
        assert pool.current_key == "stt-key-2"
        assert len(words) == 1


@pytest.mark.asyncio
async def test_live_tts_switches_key_on_429(tmp_path: Path):
    """GeminiLiveTTSProvider switches keys on 429."""
    from app.tts.providers.gemini_live import GeminiLiveTTSProvider

    out_file = tmp_path / "live-chunk-001.wav"
    pool = ApiKeyPool(["live-key-1", "live-key-2"])
    provider = GeminiLiveTTSProvider(
        api_key=pool,
        model="gemini-3.8-live",
        fallback_models=["gemini-3.1-flash-live-preview"],
    )
    voice = VoiceProfile(id="v1", model="m", voice_name="Kore", audio_profile="", scene="", director_notes="")
    seg = DubbingSegment(id="S0001", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="hi", target_text="سلام")

    calls: list[tuple[str, str]] = []

    from contextlib import asynccontextmanager

    with patch("google.genai.Client") as mock_client_cls:

        def client_side_effect(api_key):
            client = MagicMock()

            @asynccontextmanager
            async def fake_connect(model, config):
                calls.append((model, api_key))
                if api_key == "live-key-1":
                    raise Exception("429 RESOURCE_EXHAUSTED")
                session = MagicMock()
                session.send_client_content = AsyncMock()

                async def fake_receive():
                    resp = MagicMock()
                    part = MagicMock()
                    part.inline_data.data = b"\x00\x00" * 240
                    cand = MagicMock()
                    cand.parts = [part]
                    resp.server_content.model_turn = cand
                    resp.server_content.turn_complete = False
                    yield resp
                    resp_end = MagicMock()
                    resp_end.server_content.turn_complete = True
                    resp_end.server_content.model_turn = None
                    yield resp_end

                session.receive = fake_receive
                yield session

            client.aio.live.connect = fake_connect
            return client

        mock_client_cls.side_effect = client_side_effect

        out = await provider.synthesize_chunk([seg], voice, out_file)
        assert calls == [("gemini-3.8-live", "live-key-1"), ("gemini-3.8-live", "live-key-2")]
        assert provider.model == "gemini-3.8-live"
        assert pool.current_key == "live-key-2"
        assert out.exists()


def test_cli_parser_accepts_api_key_pool():
    from app.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(
        [
            "--input",
            "in.mp4",
            "--output",
            "out.mp4",
            "--api-keys",
            "keyA,keyB,keyC",
        ]
    )
    assert args.api_keys == "keyA,keyB,keyC"
