"""Gemini 3.5 Flash-Lite repair path only (PLAN section 13).

One repair request for ALL suspicious segments. Never part of the
normal translation path, never per-segment.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from app.errors import GeminiError
from app.translation.providers.gemini_flash import extract_json, response_text

MODEL_ID = "gemini-3.5-flash-lite"

REPAIR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["segments"],
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "target"],
                "properties": {
                    "id": {"type": "string"},
                    "target": {"type": "string"},
                    "duration_target_ms": {"type": "integer"},
                    "flags": {"type": "array"},
                },
            },
        }
    },
}


class GeminiFlashLiteRepair:
    """Single-batch repair for flagged segments."""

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
            response_mime_type="application/json",
            response_json_schema=REPAIR_SCHEMA,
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
            raise GeminiError("Repair returned empty response")
        return extract_json(text)

    async def repair_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One API request for all flagged segments."""
        return await asyncio.to_thread(self._call, payload)
