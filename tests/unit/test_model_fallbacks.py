"""Unit tests for multi-model fallback on errors across Gemini providers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.cli import build_parser
from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError
from app.transcription.providers.gemini_transcribe import GeminiTranscribeProvider
from app.translation.providers.gemini_flash import GeminiFlashTranslator
from app.translation.providers.gemini_flash_lite import GeminiFlashLiteRepair
from app.tts.providers.gemini_flash_tts import GeminiFlashTTSProvider


def test_cli_parser_accepts_model_overrides():
    parser = build_parser()
    args = parser.parse_args(
        [
            "--input",
            "in.mp4",
            "--output",
            "out.mp4",
            "--translation-model",
            "gemini-3.5-flash",
            "--transcribe-model",
            "gemini-2.5-flash",
            "--tts-model",
            "gemini-2.5-flash-preview-tts",
            "--repair-model",
            "gemini-3.1-flash-lite",
        ]
    )
    assert args.translation_model == "gemini-3.5-flash"
    assert args.transcribe_model == "gemini-2.5-flash"
    assert args.tts_model == "gemini-2.5-flash-preview-tts"
    assert args.repair_model == "gemini-3.1-flash-lite"


def test_translation_fallback_on_model_error():
    translator = GeminiFlashTranslator(
        api_key="test-key",
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash", "gemini-2.5-flash"],
    )

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.8-flash":
            raise Exception("503 UNAVAILABLE. High demand spike.")
        resp = MagicMock()
        resp.text = '{"segments": [{"id": "S0001", "target": "سلام"}]}'
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        result = translator._call(payload)

        assert call_models == ["gemini-3.8-flash", "gemini-3.5-flash"]
        assert translator.model_used == "gemini-3.5-flash"
        assert result["segments"][0]["target"] == "سلام"


def test_translation_all_models_fail():
    translator = GeminiFlashTranslator(
        api_key="test-key",
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    def fake_generate_content(model, contents, config):
        raise Exception(f"503 UNAVAILABLE on {model}")

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        with pytest.raises(GeminiError, match="All translation models failed"):
            translator._call(payload)


def test_repair_fallback_on_model_error():
    repair = GeminiFlashLiteRepair(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        fallback_models=["gemini-3.1-flash-lite"],
    )

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.5-flash-lite":
            raise Exception("503 UNAVAILABLE")
        resp = MagicMock()
        resp.text = '{"segments": [{"id": "S0001", "target": "سلام اصلاح شده"}]}'
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        payload = {"segments": [{"id": "S0001", "target": "سلام"}]}
        result = repair._call(payload)

        assert call_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
        assert repair.model_used == "gemini-3.1-flash-lite"
        assert result["segments"][0]["target"] == "سلام اصلاح شده"


@pytest.mark.asyncio
async def test_transcribe_fallback_on_model_error(tmp_path: Path):
    audio_file = tmp_path / "test.wav"
    audio_file.write_bytes(b"RIFFdummywav")

    provider = GeminiTranscribeProvider(
        api_key="test-key",
        model="gemini-3.5-transcribe",
        fallback_models=["gemini-2.5-flash"],
    )

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.5-transcribe":
            raise Exception("503 UNAVAILABLE")
        resp = MagicMock()
        # Mock candidate with word timestamps
        word_info = MagicMock()
        word_info.word = "hello"
        word_info.start_offset = "0.0s"
        word_info.end_offset = "0.5s"
        t = MagicMock()
        t.speaker_label = "spk_1"
        t.words = [word_info]
        part = MagicMock()
        part.audio_transcription = t
        part.text = None
        cand = MagicMock()
        cand.content.parts = [part]
        resp.candidates = [cand]
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        words = await provider.transcribe(audio_file)
        assert call_models == ["gemini-3.5-transcribe", "gemini-2.5-flash"]
        assert provider.model_used == "gemini-2.5-flash"
        assert len(words) == 1
        assert words[0].word == "hello"


def test_tts_fallback_on_model_error(tmp_path: Path):
    out_file = tmp_path / "chunk-001.wav"
    provider = GeminiFlashTTSProvider(
        api_key="test-key",
        model="gemini-3.1-flash-tts-preview",
        fallback_models=["gemini-2.5-flash-preview-tts"],
    )
    voice = VoiceProfile(id="v1", model="m", voice_name="Kore", audio_profile="", scene="", director_notes="")
    seg = DubbingSegment(id="S0001", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="hi", target_text="سلام")

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.1-flash-tts-preview":
            raise Exception("503 UNAVAILABLE")
        resp = MagicMock()
        part = MagicMock()
        part.inline_data.data = b"\x00\x00" * 480
        part.inline_data.mime_type = "audio/wav; rate=24000"
        cand = MagicMock()
        cand.content.parts = [part]
        resp.candidates = [cand]
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        out = provider._call([seg], voice, out_file)
        assert call_models == ["gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]
        assert provider.model_used == "gemini-2.5-flash-preview-tts"
        assert out.exists()


def test_tts_session_remembers_429_exhausted_model(tmp_path: Path):
    out1 = tmp_path / "chunk-001.wav"
    out2 = tmp_path / "chunk-002.wav"
    provider = GeminiFlashTTSProvider(
        api_key="test-key",
        model="gemini-3.1-flash-tts-preview",
        fallback_models=["gemini-2.5-flash-preview-tts"],
    )
    voice = VoiceProfile(id="v1", model="m", voice_name="Kore", audio_profile="", scene="", director_notes="")
    seg = DubbingSegment(id="S0001", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="hi", target_text="سلام")

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.1-flash-tts-preview":
            raise Exception("429 RESOURCE_EXHAUSTED. Quota exceeded, limit: 10")
        resp = MagicMock()
        part = MagicMock()
        part.inline_data.data = b"\x00\x00" * 480
        part.inline_data.mime_type = "audio/wav; rate=24000"
        cand = MagicMock()
        cand.content.parts = [part]
        resp.candidates = [cand]
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        # Call 1: primary hits 429, falls back to alternative model
        res1 = provider._call([seg], voice, out1)
        assert call_models == ["gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]
        assert provider.model_used == "gemini-2.5-flash-preview-tts"
        assert provider.model == "gemini-2.5-flash-preview-tts"
        assert "gemini-3.1-flash-tts-preview" in provider.exhausted_models
        assert res1.exists()

        # Call 2 in same session: must NOT call gemini-3.1-flash-tts-preview again
        call_models.clear()
        res2 = provider._call([seg], voice, out2)
        assert call_models == ["gemini-2.5-flash-preview-tts"]
        assert provider.model_used == "gemini-2.5-flash-preview-tts"
        assert res2.exists()


def test_tts_all_models_exhausted_429(tmp_path: Path):
    out_file = tmp_path / "chunk-001.wav"
    provider = GeminiFlashTTSProvider(
        api_key="test-key",
        model="gemini-3.1-flash-tts-preview",
        fallback_models=["gemini-2.5-flash-preview-tts"],
    )
    voice = VoiceProfile(id="v1", model="m", voice_name="Kore", audio_profile="", scene="", director_notes="")
    seg = DubbingSegment(id="S0001", start_ms=0, end_ms=1000, speaker_id="spk_1", source_text="hi", target_text="سلام")

    def fake_generate_content(model, contents, config):
        raise Exception(f"429 RESOURCE_EXHAUSTED on {model}")

    mock_generate = MagicMock(side_effect=fake_generate_content)
    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = mock_generate
        mock_client_cls.return_value = client_instance

        # Call 1 fails all models
        with pytest.raises(GeminiError, match="All TTS models failed"):
            provider._call([seg], voice, out_file)

        # Call 2 should fail immediately with exhausted quota without retrying generate_content
        mock_generate.reset_mock()
        with pytest.raises(GeminiError, match="exhausted quota"):
            provider._call([seg], voice, out_file)
        mock_generate.assert_not_called()


def test_translation_session_remembers_429_exhausted_model():
    translator = GeminiFlashTranslator(
        api_key="test-key",
        model="gemini-3.8-flash",
        fallback_models=["gemini-3.5-flash"],
    )

    call_models = []

    def fake_generate_content(model, contents, config):
        call_models.append(model)
        if model == "gemini-3.8-flash":
            raise Exception("429 RESOURCE_EXHAUSTED")
        resp = MagicMock()
        resp.text = '{"segments": [{"id": "S0001", "target": "سلام"}]}'
        return resp

    with patch("google.genai.Client") as mock_client_cls:
        client_instance = MagicMock()
        client_instance.models.generate_content = fake_generate_content
        mock_client_cls.return_value = client_instance

        payload = {"segments": [{"id": "S0001", "source": "Hello"}]}
        # Call 1
        translator._call(payload)
        assert call_models == ["gemini-3.8-flash", "gemini-3.5-flash"]
        assert translator.model == "gemini-3.5-flash"
        assert "gemini-3.8-flash" in translator.exhausted_models

        # Call 2
        call_models.clear()
        translator._call(payload)
        assert call_models == ["gemini-3.5-flash"]
