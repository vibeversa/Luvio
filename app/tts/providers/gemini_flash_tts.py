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
from typing import Any, Sequence

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError, is_429_or_quota_error
from app.keys import ApiKeyPool
from app.tts.prompts import build_tts_prompt

import threading

logger = logging.getLogger("app.tts.gemini_flash_tts")

MODEL_ID = "gemini-3.1-flash-tts-preview"
DEFAULT_FALLBACK_MODELS = ["gemini-2.5-flash-preview-tts"]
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
            if inline is None or not getattr(inline, "data", None):
                continue
            data = bytes(inline.data)
            mime = getattr(inline, "mime_type", "") or ""
            # Strip 44-byte WAV header if the SDK wrapped PCM in a container
            if data.startswith(b"RIFF") and len(data) > 44:
                m = re.search(r"rate=(\d+)", mime)
                if m:
                    rate = int(m.group(1))
                data = data[44:]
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
        self.fallback_models = (
            list(fallback_models)
            if fallback_models is not None
            else list(DEFAULT_FALLBACK_MODELS)
        )
        self.model_used = self.model
        self.requests_made = 0
        self.exhausted_models: set[str] = set()
        self._state_lock = threading.Lock()

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    def _call(
        self, segments: list[DubbingSegment], voice: VoiceProfile, out_path: Path
    ) -> Path:
        from google import genai
        from google.genai import types

        missing = [s.id for s in segments if not (s.target_text or "").strip()]
        if missing:
            raise OutputError(f"TTS chunk missing translations for {missing}")
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice.voice_name
                    )
                ),
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        with self._state_lock:
            all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
            candidates = [m for m in all_models if m not in self.exhausted_models]
            exhausted_copy = set(self.exhausted_models)
        if not candidates:
            raise GeminiError(
                f"All TTS models have exhausted quota for this session: {', '.join(sorted(exhausted_copy))}"
            )
        errors: list[tuple[str, str]] = []
        last_exc: Exception | None = None
        prompt_content = build_tts_prompt(segments, voice)

        for candidate_model in candidates:
            keys_to_try = self.key_pool.keys_starting_from_current()
            for key_idx, key in enumerate(keys_to_try):
                try:
                    client = genai.Client(api_key=key)
                    response = client.models.generate_content(
                        model=candidate_model,
                        contents=[prompt_content],
                        config=config,
                    )
                    pcm, rate = extract_audio_parts(response)
                    if not pcm:
                        raise GeminiError(f"TTS returned no audio from {candidate_model}")
                    self.key_pool.set_current_key(key)
                    with self._state_lock:
                        self.model_used = candidate_model
                        if candidate_model != self.model:
                            logger.info("Successfully used alternative model %s for TTS", candidate_model)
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
                                "TTS with model %s and API key %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Switching to next API key (%s)...",
                                candidate_model,
                                masked_key,
                                self.key_pool.mask_key(next_key),
                            )
                            continue
                        else:
                            with self._state_lock:
                                self.exhausted_models.add(candidate_model)
                            logger.warning(
                                "TTS with model %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded on all %d API key(s). Marking model exhausted for session. Trying alternative model...",
                                candidate_model,
                                len(keys_to_try),
                            )
                            break
                    else:
                        logger.warning(
                            "TTS with model %s failed: %s. Trying alternative model...",
                            candidate_model,
                            e,
                        )
                        break

        error_details = "; ".join(f"{m}: {err}" for m, err in errors)
        raise GeminiError(f"All TTS models failed: {error_details}") from last_exc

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
