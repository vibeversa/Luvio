"""Gemini 3.5 Transcribe provider (PLAN Stage 2).

One request per source file (<=30 min). Full file via Files API when
larger than the inline threshold, else inline bytes. Diarization and
word timestamps enabled, verbatim mode.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from app.domain.models import WordTimestamp
from app.errors import GeminiError, is_429_or_quota_error

logger = logging.getLogger("app.transcription.gemini_transcribe")

MODEL_ID = "gemini-3.5-transcribe"
INLINE_BYTE_THRESHOLD = 20 * 1024 * 1024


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
                getattr(w, "start_offset", None)
                or getattr(w, "startOffset", None)
                or getattr(w, "start_ms", 0)
            )
            end = _parse_offset(
                getattr(w, "end_offset", None)
                or getattr(w, "endOffset", None)
                or getattr(w, "end_ms", start)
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
        if isinstance(payload, dict):
            at = payload.get("audio_transcription") or payload.get("audioTranscription")
            if at:
                _extract_from_transcription(at)
            for t in payload.get("transcriptions") or []:
                _extract_from_transcription(t)
            for w in payload.get("words") or []:
                _take(w)
        else:
            at = getattr(payload, "audio_transcription", None)
            if at:
                _extract_from_transcription(at)
            for t in getattr(payload, "transcriptions", None) or []:
                _extract_from_transcription(t)
            for w in getattr(payload, "words", None) or []:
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
        if text:
            cur_ms = 0
            for w_text in text.split():
                out.append(WordTimestamp(word=w_text, start_ms=cur_ms, end_ms=cur_ms + 300, speaker="spk_1"))
                cur_ms += 300
    return out


DEFAULT_FALLBACK_MODELS = ["gemini-2.5-flash"]


class GeminiTranscribeProvider:
    """Source STT via gemini-3.5-transcribe (single batched request)."""

    def __init__(
        self,
        api_key: str,
        model: str = MODEL_ID,
        fallback_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID
        self.fallback_models = (
            list(fallback_models)
            if fallback_models is not None
            else list(DEFAULT_FALLBACK_MODELS)
        )
        self.model_used = self.model
        self.exhausted_models: set[str] = set()

    def _should_upload(self, audio_path: Path) -> bool:
        return audio_path.stat().st_size > INLINE_BYTE_THRESHOLD

    async def transcribe(
        self, audio_path: Path, *, language: str | None = None
    ) -> list[WordTimestamp]:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        mime = "audio/wav"
        contents: list = []
        if self._should_upload(audio_path):
            logger.info("uploading %s via Files API", audio_path)
            uploaded = client.files.upload(file=str(audio_path))
            contents.append(uploaded)
        else:
            contents.append(
                types.Part.from_bytes(
                    data=audio_path.read_bytes(), mime_type=mime
                )
            )
        contents.append(
            "Transcribe verbatim with word-level timestamps and speaker diarization."
        )
        config = types.GenerateContentConfig(
            audio_transcription_config=types.AudioTranscriptionConfig(
                diarization=True,
                word_timestamp=True,
                mode="VERBATIM",
                language_codes=[language] if language else None,
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        all_models = [self.model] + [m for m in self.fallback_models if m != self.model]
        candidates = [m for m in all_models if m not in self.exhausted_models]
        if not candidates:
            raise GeminiError(
                f"All transcription models have exhausted quota for this session: {', '.join(sorted(self.exhausted_models))}"
            )
        errors: list[tuple[str, str]] = []
        last_exc: Exception | None = None

        for candidate_model in candidates:
            try:
                response = client.models.generate_content(
                    model=candidate_model, contents=contents, config=config
                )
                words = words_from_response(response)
                if not words:
                    raise GeminiError(f"Transcription returned no words from {candidate_model}")
                self.model_used = candidate_model
                if candidate_model != self.model:
                    logger.info("Successfully used alternative model %s for transcription", candidate_model)
                    self.model = candidate_model
                return words
            except Exception as e:
                last_exc = e
                errors.append((candidate_model, str(e)))
                if is_429_or_quota_error(e):
                    self.exhausted_models.add(candidate_model)
                    logger.warning(
                        "Transcription with model %s failed: 429 RESOURCE_EXHAUSTED / quota exceeded. Marking model exhausted for session. Trying alternative...",
                        candidate_model,
                    )
                else:
                    logger.warning(
                        "Transcription with model %s failed: %s. Trying alternative...",
                        candidate_model,
                        e,
                    )

        error_details = "; ".join(f"{m}: {err}" for m, err in errors)
        raise GeminiError(f"All transcription models failed: {error_details}") from last_exc
