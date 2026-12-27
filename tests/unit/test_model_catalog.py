"""Unit tests for centralized model_catalog.py, drift checks, and Q4 guardrails."""

from __future__ import annotations

from app import config as app_config
from app import content_classifier, voice
from app.alignment import transcriber as alignment_transcriber
from app.domain.models import DEFAULT_FEMALE_VOICE_PROFILE, DEFAULT_MALE_VOICE_PROFILE, DubbingProject
from app.orchestration import manifest as v2manifest
from app.orchestration import model_catalog as mc
from app.orchestration.quota import ModelRegistry
from app.transcription.providers import gemini_transcribe
from app.translation import service as translation_service
from app.translation.providers import gemini_flash, gemini_flash_lite
from app.tts import service as tts_service
from app.tts.providers import gemini_flash_tts, gemini_live


class TestModelCatalogChains:
    def test_main_translation_chain_order(self) -> None:
        assert mc.MAIN_TRANSLATION_CHAIN == (
            "gemini-helium",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3-flash-preview",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        )
        assert mc.DEFAULT_TRANSLATION_MODEL == "gemini-helium"
        assert mc.MAIN_TRANSLATION_CHAIN.index("gemini-helium") < mc.MAIN_TRANSLATION_CHAIN.index("gemini-4-hydrogen")

    def test_small_task_chain_order(self) -> None:
        assert mc.SMALL_TASK_CHAIN == (
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemma-4-31b-it",
            "gemma-4-26b-a4b-it",
        )
        assert "gemini-helium" not in mc.SMALL_TASK_CHAIN
        assert "gemini-4-hydrogen" not in mc.SMALL_TASK_CHAIN

    def test_batch_tts_chain_excludes_live_models(self) -> None:
        assert mc.BATCH_TTS_CHAIN == (
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
            "gemini-3.1-flash-tts-preview",
            "gemini-2.5-flash-preview-tts",
        )
        for mid in mc.BATCH_TTS_CHAIN:
            spec = mc.get_model_spec(mid)
            assert spec is not None
            assert spec.supports_audio_output is True
            assert spec.supports_live_streaming is False

    def test_live_and_stt_chains(self) -> None:
        assert mc.BATCH_STT_CHAIN == ("gemini-3.5-transcribe", "gemini-transcribe-1")
        assert mc.LIVE_STT_CHAIN == ("gemini-transcribe-live-1", "gemini-3.5-transcribe-live")
        assert mc.LIVE_TTS_CHAIN == (
            "gemini-4-live",
            "gemini-3.8-live",
            "gemini-3.8-live-extended-thinking",
            "gemini-2.5-flash-native-audio-latest",
            "gemini-3.1-flash-live-preview",
        )
        assert mc.LIVE_TRANSLATE_CHAIN == (
            "gemini-4-live-translate",
            "gemini-3.5-live-translate-preview",
        )


class TestCatalogDriftAndCapabilities:
    def test_no_default_drift_across_modules(self) -> None:
        cfg = app_config.load_config({"GOOGLE_API_KEY": "test-key"})
        assert cfg.translation_model == mc.DEFAULT_TRANSLATION_MODEL
        assert cfg.translation_fallbacks == mc.DEFAULT_TRANSLATION_FALLBACKS
        assert cfg.transcribe_model == mc.DEFAULT_BATCH_STT_MODEL
        assert cfg.transcribe_fallbacks == mc.DEFAULT_BATCH_STT_FALLBACKS
        assert cfg.tts_model == mc.DEFAULT_BATCH_TTS_MODEL
        assert cfg.tts_fallbacks == mc.DEFAULT_BATCH_TTS_FALLBACKS
        assert cfg.live_tts_model == mc.DEFAULT_LIVE_TTS_MODEL
        assert cfg.live_tts_fallbacks == mc.DEFAULT_LIVE_TTS_FALLBACKS
        assert cfg.gemini_model == mc.DEFAULT_LIVE_TRANSLATE_MODEL
        assert cfg.live_translate_fallbacks == mc.DEFAULT_LIVE_TRANSLATE_FALLBACKS
        assert cfg.repair_model == mc.DEFAULT_REPAIR_MODEL
        assert cfg.repair_fallbacks == mc.DEFAULT_REPAIR_FALLBACKS

        proj = DubbingProject(project_id="p1", source_media="a.mp4")
        assert proj.translation_model == mc.DEFAULT_TRANSLATION_MODEL
        assert proj.tts_model == mc.DEFAULT_BATCH_TTS_MODEL
        assert proj.transcribe_model == mc.DEFAULT_BATCH_STT_MODEL
        assert DEFAULT_MALE_VOICE_PROFILE.model == mc.DEFAULT_BATCH_TTS_MODEL
        assert DEFAULT_FEMALE_VOICE_PROFILE.model == mc.DEFAULT_BATCH_TTS_MODEL

        jm = v2manifest.JobManifest(job_id="j1")
        assert jm.models["transcribe"] == mc.DEFAULT_BATCH_STT_MODEL
        assert jm.models["translation"] == mc.DEFAULT_TRANSLATION_MODEL
        assert jm.models["tts"] == mc.DEFAULT_BATCH_TTS_MODEL

        assert gemini_transcribe.MODEL_ID == mc.DEFAULT_BATCH_STT_MODEL
        assert gemini_transcribe.DEFAULT_FALLBACK_MODELS == list(mc.DEFAULT_BATCH_STT_FALLBACKS)
        assert alignment_transcriber.MODEL_ID == mc.DEFAULT_BATCH_STT_MODEL
        assert gemini_flash.MODEL_ID == mc.DEFAULT_TRANSLATION_MODEL
        assert gemini_flash.DEFAULT_FALLBACK_MODELS == list(mc.DEFAULT_TRANSLATION_FALLBACKS)
        assert gemini_flash_lite.MODEL_ID == mc.DEFAULT_REPAIR_MODEL
        assert gemini_flash_lite.DEFAULT_FALLBACK_MODELS == list(mc.DEFAULT_REPAIR_FALLBACKS)
        assert translation_service.MODEL_ID == mc.DEFAULT_TRANSLATION_MODEL
        assert translation_service.REPAIR_MODEL_ID == mc.DEFAULT_REPAIR_MODEL
        assert gemini_flash_tts.MODEL_ID == mc.DEFAULT_BATCH_TTS_MODEL
        assert gemini_flash_tts.DEFAULT_FALLBACK_MODELS == list(mc.DEFAULT_BATCH_TTS_FALLBACKS)
        assert gemini_live.MODEL_ID == mc.DEFAULT_LIVE_TTS_MODEL
        assert gemini_live.DEFAULT_FALLBACK_MODELS == list(mc.DEFAULT_LIVE_TTS_FALLBACKS)
        assert tts_service.MODEL_ID == mc.DEFAULT_BATCH_TTS_MODEL
        assert tts_service.OVERFLOW_MODEL_ID == mc.DEFAULT_LIVE_TTS_MODEL

    def test_quota_registry_fixes_live_preview_tpm(self) -> None:
        reg = ModelRegistry()
        q = reg.quota_for("gemini-3.1-flash-live-preview")
        assert q.tpm == 65_000

    def test_deprecated_model_id_remapping(self) -> None:
        assert mc.resolve_model_id("gemini-3.5-flash") == "gemini-3.8-flash"
        assert mc.resolve_model_id("gemini-2.5-flash") == "gemini-3.5-flash-lite"
        assert mc.resolve_model_id("gemini-2.5-flash-lite") == "gemini-3.5-flash-lite"
        assert mc.resolve_model_id("gemini-helium") == "gemini-helium"

    def test_q4_no_tts_only_model_on_text_or_classification_callers(self) -> None:
        assert not mc.is_tts_only_model(content_classifier.CLASSIFIER_MODEL_ID)
        assert not mc.is_tts_only_model(content_classifier.MODEL_ID)
        assert not mc.is_tts_only_model(voice.VOICE_DETECT_MODEL_ID)
        assert content_classifier.CLASSIFIER_MODEL_ID == "gemini-3.5-flash-lite"
        assert voice.VOICE_DETECT_MODEL_ID == "gemini-3.5-flash-lite"
        assert voice.DEFAULT_TTS_MODEL_ID == "gemini-3.8-flash-tts"
        assert content_classifier.DEFAULT_TTS_MODEL_ID == "gemini-3.8-flash-tts"
        assert mc.is_tts_only_model("gemini-3.1-flash-tts-preview") is True
        assert mc.is_tts_only_model("gemini-3.8-flash-tts") is True

    def test_helium_and_gemma_capabilities(self) -> None:
        assert mc.supports_capability("gemini-helium", "supports_thinking_level") is True
        assert mc.supports_capability("gemma-4-31b-it", "supports_json_schema") is False
        assert mc.supports_capability("gemma-4-26b-a4b-it", "supports_json_schema") is False
        assert mc.supports_capability("gemini-transcribe-live-1", "supports_word_timestamps") is False
        assert mc.supports_capability("gemini-3.5-transcribe", "supports_word_timestamps") is True
