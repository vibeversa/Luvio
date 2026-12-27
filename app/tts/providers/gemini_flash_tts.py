"""Gemini 3.1 Flash TTS chunk provider (PLAN Stage 5).

One request per 150-180s chunk, never per segment. Voice consistency
comes from reusing the same VoiceProfile (audio profile + scene +
director notes) for every chunk.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import struct
import threading
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_TTS_FALLBACKS,
    DEFAULT_BATCH_TTS_MODEL,
)
from app.providers.retry import execute_with_retry
from app.tts.prompts import build_tts_text_only

logger = logging.getLogger("app.tts.gemini_flash_tts")

MODEL_ID = DEFAULT_BATCH_TTS_MODEL
DEFAULT_FALLBACK_MODELS = list(DEFAULT_BATCH_TTS_FALLBACKS)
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


def _extract_riff_pcm(data: bytes) -> tuple[bytes, int | None]:
    """Extract only the WAV ``data`` chunk payload and sample rate from RIFF bytes.

    Gemini TTS responses may wrap PCM in a RIFF/WAVE container that includes
    trailing metadata chunks (e.g. C2PA / JUMB / SynthID). Slicing ``data[44:]``
    leaves those non-audio bytes in the PCM stream, producing loud crackling at
    the end of every synthesized segment.
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data, None

    sample_rate: int | None = None
    pcm_data: bytes | None = None
    offset = 12
    total = len(data)
    while offset + 8 <= total:
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        payload_start = offset + 8
        payload_end = min(total, payload_start + chunk_size)
        if chunk_id == b"fmt " and payload_end - payload_start >= 8:
            sample_rate = struct.unpack_from("<I", data, payload_start + 4)[0]
        elif chunk_id == b"data":
            pcm_data = data[payload_start:payload_end]
            # Ensure even byte length for s16 PCM
            if len(pcm_data) % 2:
                pcm_data = pcm_data[:-1]
            break
        # RIFF chunks are word-aligned (padded to even byte count)
        offset = payload_start + chunk_size + (chunk_size & 1)

    if pcm_data is not None:
        return pcm_data, sample_rate

    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            return wf.readframes(wf.getnframes()), wf.getframerate()
    except wave.Error:
        return data[44:] if len(data) > 44 else data, None


def extract_audio_parts(response: object) -> tuple[bytes, int]:
    """Concatenate inline audio parts in order -> (pcm, sample_rate)."""
    chunks: list[bytes] = []
    rate = TTS_SAMPLE_RATE
    for cand in getattr(response, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            if inline is None or not getattr(inline, "data", None):
                continue
            data = bytes(inline.data)
            mime = getattr(inline, "mime_type", "") or ""
            if data.startswith(b"RIFF") and len(data) > 12:
                pcm_data, riff_rate = _extract_riff_pcm(data)
                if riff_rate and riff_rate > 0:
                    rate = riff_rate
                else:
                    rate = _response_rate(mime)
                data = pcm_data
            chunks.append(data)
    return b"".join(chunks), rate


def write_pcm_wav(pcm: bytes, out_path: Path, rate: int = TTS_SAMPLE_RATE) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return out_path


class GeminiFlashTTSProvider:
    """Primary quality TTS path: one batched request per chunk."""

    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.model = model or MODEL_ID
        self.fallback_models = list(fallback_models) if fallback_models is not None else list(DEFAULT_FALLBACK_MODELS)
        self.model_used = self.model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()
        self._state_lock = threading.Lock()

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    def _call(self, segments: list[DubbingSegment], voice: VoiceProfile, out_path: Path) -> Path:
        from google import genai
        from google.genai import types

        missing = [s.id for s in segments if not (s.target_text or "").strip()]
        if missing:
            raise OutputError(f"TTS chunk missing translations for {missing}")
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice.voice_name)
                ),
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        prompt_content = build_tts_text_only(segments)

        def _execute(model: str, api_key: str) -> Path:
            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model=model,
                contents=[prompt_content],
                config=config,
            )
            pcm, rate = extract_audio_parts(response)
            if not pcm:
                raise GeminiError(f"TTS returned no audio from {model}")
            return write_pcm_wav(pcm, out_path, rate)

        return execute_with_retry(
            key_pool=self.key_pool,
            model=self.model,
            fallback_models=self.fallback_models,
            exhausted_models=self.exhausted_models,
            operation_label="TTS",
            fn=_execute,
            state_target=self,
            state_lock=self._state_lock,
            logger=logger,
        )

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
