"""Gemini 3.8 Live overflow TTS fallback (PLAN sections 27-28, 54).

Unlimited-RPD escape hatch when the primary 3.1 TTS daily budget is
exhausted. Same chunk-level interface as the primary provider.

Do NOT enable throughput mode by default: the Live model must be
benchmarked against 3.1 Flash TTS first (service gates it behind
``live_benchmark_passed``).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import (
    DEFAULT_API_SURFACE,
    DEFAULT_LIVE_TTS_FALLBACKS,
    DEFAULT_LIVE_TTS_MODEL,
    filter_chain_by_api_surface,
)
from app.providers.retry import execute_with_retry_async
from app.tts.prompts import build_tts_text_only
from app.tts.providers.gemini_flash_tts import write_pcm_wav

logger = logging.getLogger("app.tts.gemini_live")

MODEL_ID = DEFAULT_LIVE_TTS_MODEL
DEFAULT_FALLBACK_MODELS = list(DEFAULT_LIVE_TTS_FALLBACKS)


class GeminiLiveTTSProvider:
    """Overflow TTS via a Live text-in/audio-out session (one per chunk)."""

    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
        api_surface: str = DEFAULT_API_SURFACE,
    ) -> None:
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.api_surface = api_surface
        self.model = model or MODEL_ID
        raw_fallbacks = list(fallback_models) if fallback_models is not None else list(DEFAULT_FALLBACK_MODELS)
        self.fallback_models = list(filter_chain_by_api_surface(raw_fallbacks, api_surface=self.api_surface))
        self.model_used = self.model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    async def synthesize_chunk(
        self,
        segments: list[DubbingSegment],
        voice: VoiceProfile,
        out_path: Path,
    ) -> Path:
        from google import genai
        from google.genai import types

        missing = [s.id for s in segments if not (s.target_text or "").strip()]
        if missing:
            raise OutputError(f"TTS chunk missing translations for {missing}")
        sys_instruction = (
            "You are a professional voice-dubbing narrator. "
            "Your ONLY job is to read aloud verbatim the exact utterances provided by the user, "
            "in order, with a natural, expressive, human spoken Persian delivery and brief natural pauses "
            "between blank-line-separated utterances. "
            "Do NOT reply conversationally, do NOT acknowledge these instructions, do NOT add any intro "
            "or outro words, and do NOT omit any sentence (especially the final line)."
        )
        if voice.audio_profile:
            sys_instruction += f"\nVoice profile: {voice.audio_profile.strip()}"
        if voice.director_notes:
            sys_instruction += f"\nDelivery notes: {voice.director_notes.strip()}"
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=sys_instruction,
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice.voice_name)
                ),
            ),
        )
        prompt = build_tts_text_only(segments)
        rate = 24000

        async def _execute(model: str, api_key: str) -> Path:
            pcm_parts: list[bytes] = []
            client = genai.Client(api_key=api_key)
            async with client.aio.live.connect(model=model, config=config) as session:
                await session.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(text=prompt)]),
                    turn_complete=True,
                )
                async for response in session.receive():
                    server_content = getattr(response, "server_content", None)
                    if server_content is None:
                        continue
                    if getattr(server_content, "turn_complete", False):
                        break
                    model_turn = getattr(server_content, "model_turn", None)
                    if not model_turn:
                        continue
                    for part in model_turn.parts:
                        inline = getattr(part, "inline_data", None)
                        if inline is not None and inline.data:
                            pcm_parts.append(bytes(inline.data))
            pcm = b"".join(pcm_parts)
            if not pcm:
                raise GeminiError(f"Live TTS returned no audio from {model}")
            return write_pcm_wav(pcm, out_path, rate)

        return await execute_with_retry_async(
            key_pool=self.key_pool,
            model=self.model,
            fallback_models=self.fallback_models,
            exhausted_models=self.exhausted_models,
            operation_label="Live TTS",
            fn=_execute,
            state_target=self,
            logger=logger,
        )
