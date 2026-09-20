"""Gemini 3.1 Flash TTS chunk provider (PLAN Stage 5).

One request per 150-180s chunk, never per segment. Voice consistency
comes from reusing the same VoiceProfile (audio profile + scene +
director notes) for every chunk.
"""

from __future__ import annotations

import asyncio
import logging
import re
import wave
from pathlib import Path
from typing import Any

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError
from app.tts.prompts import build_tts_prompt

logger = logging.getLogger("app.tts.gemini_flash_tts")

MODEL_ID = "gemini-3.1-flash-tts-preview"
TTS_SAMPLE_RATE = 24000


def _response_rate(mime: str | None) -> int:
    if mime:
        m = re.search(r"rate=(\d+)", mime)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return TTS_SAMPLE_RATE


def extract_audio_parts(response: object) -> tuple[bytes, int]:
    """Concatenate inline audio parts in order -> (pcm, sample_rate)."""
    chunks: list[bytes] = []
    rate = TTS_SAMPLE_RATE
    for cand in getattr(response, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None)
            if data:
                chunks.append(bytes(data))
                rate = _response_rate(getattr(inline, "mime_type", None))
    return b"".join(chunks), rate


def write_pcm_wav(pcm: bytes, path: Path, sample_rate: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return path


class GeminiFlashTTSProvider:
    """Primary quality TTS path: one batched request per chunk."""

    def __init__(self, api_key: str, model: str = MODEL_ID) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID
        self.requests_made = 0

    def _call(
        self, segments: list[DubbingSegment], voice: VoiceProfile, out_path: Path
    ) -> Path:
        from google import genai
        from google.genai import types

        missing = [s.id for s in segments if not (s.target_text or "").strip()]
        if missing:
            raise OutputError(f"TTS chunk missing translations for {missing}")
        client = genai.Client(api_key=self.api_key)
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice.voice_name
                    )
                ),
            ),
        )
        try:
            response = client.models.generate_content(
                model=self.model,
                contents=[build_tts_prompt(segments, voice)],
                config=config,
            )
        except Exception as e:
            raise GeminiError(str(e)) from e
        self.requests_made += 1
        pcm, rate = extract_audio_parts(response)
        if not pcm:
            raise GeminiError("TTS returned no audio")
        return write_pcm_wav(pcm, out_path, rate)

    async def synthesize_chunk(
        self,
        segments: list[DubbingSegment],
        voice: VoiceProfile,
        out_path: Path,
    ) -> Path:
        return await asyncio.to_thread(self._call, segments, voice, out_path)


def parse_response_audio(response: Any) -> tuple[bytes, int]:
    """Test seam for audio extraction."""
    return extract_audio_parts(response)
