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

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError
from app.tts.prompts import build_tts_prompt
from app.tts.providers.gemini_flash_tts import write_pcm_wav

logger = logging.getLogger("app.tts.gemini_live")

MODEL_ID = "gemini-3.8-live"


class GeminiLiveTTSProvider:
    """Overflow TTS via a Live text-in/audio-out session (one per chunk)."""

    def __init__(self, api_key: str, model: str = MODEL_ID) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID
        self.requests_made = 0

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
        client = genai.Client(api_key=self.api_key)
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
        pcm_parts: list[bytes] = []
        rate = 24000
        try:
            async with client.aio.live.connect(model=self.model, config=config) as session:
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
        except Exception as e:
            raise GeminiError(str(e)) from e
        self.requests_made += 1
        pcm = b"".join(pcm_parts)
        if not pcm:
            raise GeminiError("Live TTS returned no audio")
        return write_pcm_wav(pcm, out_path, rate)
