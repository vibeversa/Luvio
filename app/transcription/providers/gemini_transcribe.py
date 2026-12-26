"""Gemini 3.5 Transcribe provider (PLAN Stage 2).

One request per source file (<=30 min). Full file via Files API when
larger than the inline threshold, else inline bytes. Diarization and
word timestamps enabled, verbatim mode.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path

from app.domain.models import WordTimestamp
from app.errors import GeminiError
from app.keys import ApiKeyPool
from app.orchestration.model_catalog import (
    DEFAULT_BATCH_STT_FALLBACKS,
    DEFAULT_BATCH_STT_MODEL,
)
from app.providers.retry import execute_with_retry

logger = logging.getLogger("app.transcription.gemini_transcribe")

MODEL_ID = DEFAULT_BATCH_STT_MODEL
INLINE_BYTE_THRESHOLD = 90 * 1024 * 1024


def _parse_offset(value: object) -> int:
    """Accept '1.242s', 1242, '1242ms', timedelta -> ms int."""
    if value is None:
        return 0
    if hasattr(value, "total_seconds"):
        return int(value.total_seconds() * 1000)
    if hasattr(value, "nanos") or hasattr(value, "seconds"):
        return int(getattr(value, "seconds", 0) * 1000 + getattr(value, "nanos", 0) // 1_000_000)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value * 1000)
    s = str(value).strip().lower()
    m = re.fullmatch(r"([\d.]+)\s*s", s)
    if m:
        return int(float(m.group(1)) * 1000)
    m = re.fullmatch(r"([\d.]+)\s*ms", s)
    if m:
        return int(float(m.group(1)))
    try:
        f = float(s)
        if "." in s or f < 100:
            return int(f * 1000)
        return int(f)
    except ValueError:
        return 0


def words_from_response(payload: object) -> list[WordTimestamp]:
    """Best-effort parse of SDK word infos into WordTimestamp list."""
    out: list[WordTimestamp] = []

    def _take(w: object, speaker: str = "spk_1") -> None:
        if isinstance(w, dict):
            word = str(w.get("word") or w.get("text") or "").strip()
            start = _parse_offset(w.get("start_offset") or w.get("startOffset") or w.get("start_ms", 0))
            end = _parse_offset(w.get("end_offset") or w.get("endOffset") or w.get("end_ms", start))
            spk = str(w.get("speaker") or w.get("speaker_label") or w.get("speakerLabel") or speaker)
        else:
            word = str(getattr(w, "word", "") or getattr(w, "text", "") or "").strip()
            start = _parse_offset(
                getattr(w, "start_offset", None) or getattr(w, "startOffset", None) or getattr(w, "start_ms", 0)
            )
            end = _parse_offset(
                getattr(w, "end_offset", None) or getattr(w, "endOffset", None) or getattr(w, "end_ms", start)
            )
            spk = str(
                getattr(w, "speaker", None)
                or getattr(w, "speaker_label", None)
                or getattr(w, "speakerLabel", None)
                or speaker
            )
        if word:
            if end <= start:
                end = start + 50
            out.append(WordTimestamp(word=word, start_ms=start, end_ms=end, speaker=spk))

    if isinstance(payload, list):
        for item in payload:
            _take(item)
        return out

    def _extract_from_transcription(t: object, default_spk: str = "spk_1") -> None:
        if not t:
            return
        if isinstance(t, dict):
            spk = str(t.get("speaker_label") or t.get("speakerLabel") or t.get("speaker") or default_spk)
            for w in t.get("words") or []:
                _take(w, spk)
        else:
            spk = str(
                getattr(t, "speaker_label", None)
                or getattr(t, "speakerLabel", None)
                or getattr(t, "speaker", None)
                or default_spk
            )
            for w in getattr(t, "words", None) or []:
                _take(w, spk)

    candidates = getattr(payload, "candidates", None)
    if candidates is None and isinstance(payload, dict):
        candidates = payload.get("candidates")

    for cand in candidates or []:
        if isinstance(cand, dict):
            at = cand.get("audio_transcription") or cand.get("audioTranscription")
            if at:
                _extract_from_transcription(at)
            for t in cand.get("transcriptions") or []:
                _extract_from_transcription(t)
            content = cand.get("content")
        else:
            at = getattr(cand, "audio_transcription", None)
            if at:
                _extract_from_transcription(at)
            for t in getattr(cand, "transcriptions", None) or []:
                _extract_from_transcription(t)
            content = getattr(cand, "content", None)

        if content is not None:
            parts = content.get("parts") if isinstance(content, dict) else getattr(content, "parts", None)
            for part in parts or []:
                if isinstance(part, dict):
                    at = part.get("audio_transcription") or part.get("audioTranscription")
                    if at:
                        _extract_from_transcription(at)
                    for t in part.get("transcriptions") or []:
                        _extract_from_transcription(t)
                    for w in part.get("words") or []:
                        _take(w)
                else:
                    at = getattr(part, "audio_transcription", None)
                    if at:
                        _extract_from_transcription(at)
                    for t in getattr(part, "transcriptions", None) or []:
                        _extract_from_transcription(t)
                    for w in getattr(part, "words", None) or []:
                        _take(w)

    if not out:
        # Fallback: extract text directly from parts without triggering SDK non-text warning
        text_parts: list[str] = []
        for cand in candidates or []:
            content = cand.get("content") if isinstance(cand, dict) else getattr(cand, "content", None)
            if content is not None:
                parts = content.get("parts") if isinstance(content, dict) else getattr(content, "parts", None)
                for part in parts or []:
                    t_val = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
                    if t_val:
                        text_parts.append(str(t_val))
        text = " ".join(text_parts).strip()
        if not text:
            try:
                text = str(getattr(payload, "text", "") or "").strip()
            except Exception:
                text = ""
        if text and not out:
            from app.errors import TranscriptionTimingError

            raise TranscriptionTimingError(
                "Transcription returned text without word timestamps; "
                "this pipeline requires real word timing data and will not fabricate it."
            )
    return out


DEFAULT_FALLBACK_MODELS: list[str] = list(DEFAULT_BATCH_STT_FALLBACKS)


class GeminiTranscribeProvider:
    """Source STT via gemini-3.5-transcribe (single batched request)."""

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
        self.exhausted_models: set[str] = set()

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    def _should_upload(self, audio_path: Path) -> bool:
        return audio_path.stat().st_size > INLINE_BYTE_THRESHOLD

    async def transcribe(self, audio_path: Path, *, language: str | None = None) -> list[WordTimestamp]:
        from google import genai
        from google.genai import types

        mime = "audio/wav"
        should_upload = self._should_upload(audio_path)
        audio_bytes = None if should_upload else audio_path.read_bytes()

        lang_code = (
            None
            if (not language or str(language).strip().lower() in ("auto", "detect", "none"))
            else str(language).strip()
        )
        config = types.GenerateContentConfig(
            audio_transcription_config=types.AudioTranscriptionConfig(
                diarization=True,
                word_timestamp=True,
                mode="VERBATIM",
                language_codes=[lang_code] if lang_code else None,
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        def _execute(model: str, api_key: str) -> list[WordTimestamp]:
            client = genai.Client(api_key=api_key)
            contents: list = []
            uploaded = None
            try:
                if should_upload:
                    logger.info("uploading %s via Files API", audio_path)
                    uploaded = client.files.upload(file=str(audio_path))
                    contents.append(uploaded)
                else:
                    contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=mime))
                contents.append("Transcribe verbatim with word-level timestamps and speaker diarization.")
                response = client.models.generate_content(model=model, contents=contents, config=config)
                words = words_from_response(response)
                if not words:
                    raise GeminiError(f"Transcription returned no words from {model}")
                return words
            finally:
                if uploaded is not None:
                    try:
                        client.files.delete(name=uploaded.name)
                    except Exception:
                        pass

        return execute_with_retry(
            key_pool=self.key_pool,
            model=self.model,
            fallback_models=self.fallback_models,
            exhausted_models=self.exhausted_models,
            operation_label="transcription",
            fn=_execute,
            state_target=self,
            logger=logger,
        )
