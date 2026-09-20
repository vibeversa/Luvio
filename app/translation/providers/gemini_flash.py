"""Gemini 3.8 Flash whole-script translator (PLAN Stage 4).

Single request for the entire dubbing script. Never per-segment.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app.errors import GeminiError
from app.translation.prompts import SYSTEM_INSTRUCTIONS, TRANSLATION_RESPONSE_SCHEMA

logger = logging.getLogger("app.translation.gemini_flash")

MODEL_ID = "gemini-3.8-flash"


def extract_json(text: str) -> dict[str, Any]:
    """Parse model JSON, tolerating markdown fences."""
    raw = text.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GeminiError(f"Translation response is not valid JSON: {e}") from e
    if not isinstance(parsed, dict):
        raise GeminiError("Translation response must be a JSON object")
    return parsed


def response_text(response: object) -> str:
    text = getattr(response, "text", "")
    if isinstance(text, str) and text.strip():
        return text
    chunks: list[str] = []
    for cand in getattr(response, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            t = getattr(part, "text", "")
            if t:
                chunks.append(t)
    return "".join(chunks)


class GeminiFlashTranslator:
    """Raw whole-script translation call. Service owns validation/apply."""

    def __init__(self, api_key: str, model: str = MODEL_ID) -> None:
        if not api_key or not api_key.strip():
            from app.errors import AuthenticationError

            raise AuthenticationError("GOOGLE_API_KEY is required but not set")
        self.api_key = api_key
        self.model = model or MODEL_ID
        self.requests_made = 0

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTIONS,
            response_mime_type="application/json",
            response_json_schema=TRANSLATION_RESPONSE_SCHEMA,
            temperature=0.2,
        )
        try:
            response = client.models.generate_content(
                model=self.model,
                contents=[json.dumps(payload, ensure_ascii=False)],
                config=config,
            )
        except Exception as e:
            raise GeminiError(str(e)) from e
        self.requests_made += 1
        text = response_text(response)
        if not text.strip():
            raise GeminiError("Translation returned empty response")
        return extract_json(text)

    async def translate_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One API request for the whole payload."""
        return await asyncio.to_thread(self._call, payload)
