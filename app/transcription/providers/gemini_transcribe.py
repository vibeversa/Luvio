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
from app.errors import GeminiError

logger = logging.getLogger("app.transcription.gemini_transcribe")

MODEL_ID = "gemini-3.5-transcribe"
INLINE_BYTE_THRESHOLD = 20 * 1024 * 1024


def _parse_offset(value: object) -> int:
    """Accept '1.242s', 1242, '1242ms' -> ms int."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        v = float(value)
        return int(v * 1000) if v < 10_000 else int(v)
    s = str(value).strip().lower()
    m = re.fullmatch(r"([\d.]+)\s*s", s)
    if m:
        return int(float(m.group(1)) * 1000)
    m = re.fullmatch(r"([\d.]+)\s*ms", s)
    if m:
        return int(float(m.group(1)))
    try:
        return int(float(s) * 1000)
    except ValueError:
        return 0


def words_from_response(payload: object) -> list[WordTimestamp]:
    """Best-effort parse of SDK word infos into WordTimestamp list."""
    out: list[WordTimestamp] = []

    def _take(w: object, speaker: str = "spk_1") -> None:
        if isinstance(w, dict):
            word = str(w.get("word") or w.get("text") or "")
            start = _parse_offset(w.get("start_offset", w.get("start_ms", 0)))
            end = _parse_offset(w.get("end_offset", w.get("end_ms", start)))
            spk = str(w.get("speaker") or w.get("speaker_label") or speaker)
        else:
            word = str(getattr(w, "word", "") or "")
            start = _parse_offset(getattr(w, "start_offset", 0))
            end = _parse_offset(getattr(w, "end_offset", start))
            spk = str(getattr(w, "speaker_label", speaker) or speaker)
        if word:
            out.append(WordTimestamp(word=word, start_ms=start, end_ms=end, speaker=spk))

    if isinstance(payload, list):
        for item in payload:
            _take(item)
        return out
    # SDK response: candidates -> content -> parts, or transcriptions.
    for cand in getattr(payload, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            for w in getattr(part, "words", None) or []:
                _take(w)
        for t in getattr(cand, "transcriptions", None) or []:
            for w in getattr(t, "words", None) or []:
                _take(w, str(getattr(t, "speaker_label", "spk_1") or "spk_1"))
    text = ""
    try:
        text = str(getattr(payload, "text", "") or "")
    except Exception:
        text = ""
    if not out and text.strip():
        # Fallback: no word timings returned; single pseudo-word span.
        out.append(WordTimestamp(word=text.strip(), start_ms=0, end_ms=0))
    return out


class GeminiTranscribeProvider:
    """Source STT via gemini-3.5-transcribe (single batched request)."""

    def __init__(self, api_key: str, model: str = MODEL_ID) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID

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
            )
        )
        try:
            response = client.models.generate_content(
                model=self.model, contents=contents, config=config
            )
        except Exception as e:
            raise GeminiError(str(e)) from e
        words = words_from_response(response)
        if not words:
            raise GeminiError("Transcription returned no words")
        return words
