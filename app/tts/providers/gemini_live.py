"""Gemini 3.8 Live overflow TTS fallback (PLAN sections 27-28, 54).

Unlimited-RPD escape hatch when the primary 3.1 TTS daily budget is
exhausted. Same chunk-level interface as the primary provider.

Do NOT enable throughput mode by default: the Live model must be
benchmarked against 3.1 Flash TTS first (service gates it behind
``live_benchmark_passed``).
"""

from __future__ import annotations

import logging
from pathlib import Path

from typing import Sequence

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError, is_429_or_quota_error
from app.keys import ApiKeyPool
from app.tts.prompts import build_tts_prompt
from app.tts.providers.gemini_flash_tts import write_pcm_wav

logger = logging.getLogger("app.tts.gemini_live")

MODEL_ID = "gemini-3.8-live"
DEFAULT_FALLBACK_MODELS = ["gemini-3.1-flash-live-preview"]


class GeminiLiveTTSProvider:
    """Overflow TTS via a Live text-in/audio-out session (one per chunk)."""

    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.model = model or MODEL_ID
        self.fallback_models = (
            list(fallback_models)
            if fallback_models is not None
            else list(DEFAULT_FALLBACK_MODELS)
        )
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
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice.voice_name
                    )
                ),
            ),
        )
        prompt = build_tts_prompt(segments, voice)
        all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
        candidates = [m for m in all_models if m not in self.exhausted_models]
        if not candidates:
            raise GeminiError(
                f"All Live TTS models have exhausted quota for this session: {', '.join(sorted(self.exhausted_models))}"
            )
        errors: list[tuple[str, str]] = []
        last_exc: Exception | None = None
        rate = 24000

        for candidate_model in candidates:
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                pcm_parts: list[bytes] = []
                try:
                    client = genai.Client(api_key=key)
                    async with client.aio.live.connect(model=candidate_model, config=config) as session:
                        await session.send_client_content(
                            turns=types.Content(
                                role="user", parts=[types.Part(text=prompt)]
                            ),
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
                        raise GeminiError(f"Live TTS returned no audio from {candidate_model}")
                    self.key_pool.set_current_key(key)
                    self.model_used = candidate_model
                    if candidate_model != self.model:
                        logger.info("Successfully used alternative model %s for Live TTS", candidate_model)
                        self.model = candidate_model
                    self.requests_made += 1
                    return write_pcm_wav(pcm, out_path, rate)
                except Exception as e:
                    last_exc = e
                    masked_key = self.key_pool.mask_key(key)
                    errors.append((f"{candidate_model}[{masked_key}]", str(e)))
                    if is_429_or_quota_error(e):
                        if key_idx < len(keys_to_try) - 1:
                            next_key = keys_to_try[key_idx + 1]
                            self.key_pool.set_current_key(next_key)
                            logger.warning(
                                "Live TTS with model %s and API key %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Switching to next API key (%s)...",
                                candidate_model,
                                masked_key,
                                self.key_pool.mask_key(next_key),
                            )
                            continue
                        else:
                            self.exhausted_models.add(candidate_model)
                            logger.warning(
                                "Live TTS with model %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded on all %d API key(s). Marking model exhausted for session. Trying alternative model...",
                                candidate_model,
                                len(keys_to_try),
                            )
                            break
                    else:
                        logger.warning(
                            "Live TTS with model %s failed: %s. Trying alternative...",
                            candidate_model,
                            e,
                        )
                        break

        error_details = "; ".join(f"{m}: {err}" for m, err in errors)
        raise GeminiError(f"All Live TTS models failed: {error_details}") from last_exc
